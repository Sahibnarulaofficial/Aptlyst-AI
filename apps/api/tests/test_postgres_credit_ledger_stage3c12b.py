"""PostgreSQL 16 integration tests for Stage 3C.1.2B.2 credit ledger database foundation.

Executed in GitHub Actions against a disposable PostgreSQL 16 database.
Skipped locally unless POSTGRES_TEST_URL / REQUIRE_POSTGRES_TESTS=1 is configured.

Isolation strategy (Stage 3C.1.2B.3):
- Every test runs inside an outer transaction opened on a dedicated async connection
  that is ALWAYS rolled back during fixture teardown.
- Sub-operations that are expected to fail execute inside nested SAVEPOINTs so the
  outer transaction stays healthy without ever disabling append-only triggers or
  weakening ON DELETE RESTRICT foreign keys.
- Deferred constraint triggers (`trg_credit_ledger_expiry_requires_lifecycle`) are
  explicitly forced with `SET CONSTRAINTS ALL IMMEDIATE` inside nested savepoints.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import uuid

from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from tests.postgres_api_test_helper import (
    SKIP_IF_OPTIONAL_POSTGRES,
    resolve_verified_async_pg_engine,
)
from tests.postgres_test_guard import resolve_verified_pg_engine

pytestmark = [SKIP_IF_OPTIONAL_POSTGRES, pytest.mark.pg_stage3c12b_integration]


@pytest_asyncio.fixture
async def pg16_tx_session():
    """Yield an AsyncSession bound to an always-rolled-back outer PG16 transaction."""
    engine, _, _ = await resolve_verified_async_pg_engine()
    async with engine.connect() as conn:
        outer_tx = await conn.begin()
        session = AsyncSession(bind=conn, expire_on_commit=False)
        try:
            yield session, conn
        finally:
            await session.close()
            if outer_tx.is_active:
                await outer_tx.rollback()
    await engine.dispose()


def _sqlstate(exc: DBAPIError) -> str | None:
    orig = getattr(exc, "orig", None)
    return getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)


async def _seed_org_and_period(session: AsyncSession, org_id: uuid.UUID, bp_id: uuid.UUID) -> None:
    now = datetime.now(timezone.utc)
    await session.execute(
        text("INSERT INTO public.organizations (id, name) VALUES (:id, :name)"),
        {"id": org_id, "name": f"Test Org {org_id}"},
    )
    await session.execute(
        text(
            "INSERT INTO public.organization_billing_periods "
            "(id, organization_id, period_start, period_end, plan_tier, monthly_token_quota, is_active, is_blocked) "
            "VALUES (:id, :org_id, :ps, :pe, 'free', 100000, true, false)"
        ),
        {"id": bp_id, "org_id": org_id, "ps": now - timedelta(days=1), "pe": now + timedelta(days=30)},
    )


def test_pg16_credit_ledger_migration_downgrade_and_reupgrade() -> None:
    engine, _, _ = resolve_verified_pg_engine()
    cfg = AlembicConfig("alembic.ini")
    try:
        alembic_command.downgrade(cfg, "d7e8f9a0b1c6")
        with engine.connect() as conn:
            assert conn.execute(text("SELECT to_regclass('public.credit_accounts')")).scalar_one() is None
            assert conn.execute(text("SELECT to_regclass('public.credit_ledger_entries')")).scalar_one() is None
            assert conn.execute(text("SELECT to_regclass('public.credit_account_lifecycle_events')")).scalar_one() is None

        alembic_command.upgrade(cfg, "head")
        with engine.connect() as conn:
            ver = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            assert ver == "f9a0b1c2d3e8"
            assert conn.execute(text("SELECT to_regclass('public.credit_accounts')")).scalar_one() == "credit_accounts"
            assert conn.execute(text("SELECT to_regclass('public.credit_ledger_entries')")).scalar_one() == "credit_ledger_entries"
            assert conn.execute(text("SELECT to_regclass('public.credit_account_lifecycle_events')")).scalar_one() == "credit_account_lifecycle_events"
    finally:
        alembic_command.upgrade(cfg, "head")
        engine.dispose()


@pytest.mark.asyncio
async def test_pg16_roles_rls_and_no_direct_table_privileges(pg16_tx_session) -> None:
    session, _ = pg16_tx_session
    roles = (
        await session.execute(
            text(
                "SELECT rolname, rolsuper, rolcreatedb, rolcreaterole, rolinherit "
                "FROM pg_catalog.pg_roles "
                "WHERE rolname IN ('aptlyst_migrator', 'aptlyst_app', 'aptlyst_billing')"
            )
        )
    ).all()
    by_name = {r.rolname: r for r in roles}
    assert set(by_name.keys()) == {"aptlyst_migrator", "aptlyst_app", "aptlyst_billing"}
    for name in ("aptlyst_app", "aptlyst_billing"):
        assert by_name[name].rolsuper is False
        assert by_name[name].rolcreatedb is False
        assert by_name[name].rolcreaterole is False
        assert by_name[name].rolinherit is False

    # RLS enabled on all three tables
    rls_rows = (
        await session.execute(
            text(
                "SELECT relname, relrowsecurity FROM pg_catalog.pg_class "
                "WHERE relname IN ('credit_accounts', 'credit_ledger_entries', 'credit_account_lifecycle_events')"
            )
        )
    ).all()
    assert len(rls_rows) == 3
    assert all(r.relrowsecurity is True for r in rls_rows)

    # Runtime roles have zero direct privileges on ledger/lifecycle/accounts
    for role_name in ("aptlyst_app", "aptlyst_billing"):
        for tbl in (
            "public.credit_accounts",
            "public.credit_ledger_entries",
            "public.credit_account_lifecycle_events",
        ):
            for priv in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE"):
                has_priv = (
                    await session.execute(
                        text("SELECT pg_catalog.has_table_privilege(:r, :t, :p)"),
                        {"r": role_name, "t": tbl, "p": priv},
                    )
                ).scalar_one()
                assert has_priv is False, f"{role_name} unexpectedly has {priv} on {tbl}"


@pytest.mark.asyncio
async def test_pg16_append_only_triggers_block_update_delete_truncate(pg16_tx_session) -> None:
    session, _ = pg16_tx_session
    org_id, bp_id, acct_id, entry_id, lc_id = (uuid.uuid4() for _ in range(5))

    await _seed_org_and_period(session, org_id, bp_id)
    await session.execute(
        text(
            "INSERT INTO public.credit_accounts (id, organization_id, billing_period_id, pool_type) "
            "VALUES (:id, :org, :bp, 'trial')"
        ),
        {"id": acct_id, "org": org_id, "bp": bp_id},
    )
    # Seed 50 available credits so expiry=50 passes C.2's BEFORE INSERT validator
    # and reaches the deferred 1:1 expiry/lifecycle constraint trigger.
    await session.execute(
        text(
            "INSERT INTO public.credit_ledger_entries "
            "(id, credit_account_id, organization_id, billing_period_id, pool_type, entry_type, amount_credits, idempotency_key) "
            "VALUES (:id, :acct, :org, :bp, 'trial', 'trial_grant', 50, 'g-exp-seed')"
        ),
        {"id": uuid.uuid4(), "acct": acct_id, "org": org_id, "bp": bp_id},
    )
    await session.execute(
        text(
            "INSERT INTO public.credit_ledger_entries "
            "(id, credit_account_id, organization_id, billing_period_id, pool_type, entry_type, amount_credits, idempotency_key) "
            "VALUES (:id, :acct, :org, :bp, 'trial', 'trial_grant', 100, 'grant-1')"
        ),
        {"id": entry_id, "acct": acct_id, "org": org_id, "bp": bp_id},
    )
    await session.execute(
        text(
            "INSERT INTO public.credit_account_lifecycle_events "
            "(id, organization_id, credit_account_id, billing_period_id, pool_type, event_type, "
            "new_status, expired_amount, ledger_entry_id, idempotency_key, context_fingerprint, auth_key_id, actor_role) "
            "VALUES (:id, :org, :acct, :bp, 'trial', 'provisioned', 'active', 0, NULL, 'prov-1', :fp, 'k1', 'aptlyst_billing')"
        ),
        {"id": lc_id, "org": org_id, "acct": acct_id, "bp": bp_id, "fp": "a" * 64},
    )

    # Use multi-table TRUNCATE for credit_ledger_entries so PostgreSQL checks the
    # BEFORE TRUNCATE trigger instead of aborting early with FK FeatureNotSupportedError (0A000).
    cases = [
        (f"UPDATE public.credit_ledger_entries SET amount_credits = 200 WHERE id = '{entry_id}'", "UPDATE"),
        (f"DELETE FROM public.credit_ledger_entries WHERE id = '{entry_id}'", "DELETE"),
        ("TRUNCATE public.credit_ledger_entries, public.credit_account_lifecycle_events", "TRUNCATE"),
        (f"UPDATE public.credit_account_lifecycle_events SET expired_amount = 1 WHERE id = '{lc_id}'", "UPDATE"),
        (f"DELETE FROM public.credit_account_lifecycle_events WHERE id = '{lc_id}'", "DELETE"),
        ("TRUNCATE public.credit_account_lifecycle_events", "TRUNCATE"),
    ]
    for stmt, expected_op in cases:
        with pytest.raises(DBAPIError) as exc_info:
            async with session.begin_nested():
                await session.execute(text(stmt))
        err = exc_info.value
        assert _sqlstate(err) == "P0001", f"Expected trigger SQLSTATE P0001 for {stmt}, got {_sqlstate(err)}: {err}"
        msg = str(err)
        assert "append-only" in msg
        assert expected_op in msg


@pytest.mark.asyncio
async def test_pg16_bidirectional_expiry_integrity_and_zero_balance_expiry(pg16_tx_session) -> None:
    session, _ = pg16_tx_session
    org_id, bp_id, acct_id = (uuid.uuid4() for _ in range(3))

    await _seed_org_and_period(session, org_id, bp_id)
    await session.execute(
        text(
            "INSERT INTO public.credit_accounts (id, organization_id, billing_period_id, pool_type) "
            "VALUES (:id, :org, :bp, 'trial')"
        ),
        {"id": acct_id, "org": org_id, "bp": bp_id},
    )
    # Seed 50 available credits so expiry=50 passes C.2's BEFORE INSERT validator
    # and reaches the deferred 1:1 expiry/lifecycle constraint trigger.
    await session.execute(
        text(
            "INSERT INTO public.credit_ledger_entries "
            "(id, credit_account_id, organization_id, billing_period_id, pool_type, entry_type, amount_credits, idempotency_key) "
            "VALUES (:id, :acct, :org, :bp, 'trial', 'trial_grant', 50, 'g-exp-seed')"
        ),
        {"id": uuid.uuid4(), "acct": acct_id, "org": org_id, "bp": bp_id},
    )

    # 1. Orphan positive expiry MUST fail when deferred constraints are evaluated
    orphan_id = uuid.uuid4()
    with pytest.raises(DBAPIError) as exc_info:
        async with session.begin_nested():
            await session.execute(
                text(
                    "INSERT INTO public.credit_ledger_entries "
                    "(id, credit_account_id, organization_id, billing_period_id, pool_type, entry_type, amount_credits, idempotency_key) "
                    "VALUES (:id, :acct, :org, :bp, 'trial', 'expiry', 50, 'exp-orphan')"
                ),
                {"id": orphan_id, "acct": acct_id, "org": org_id, "bp": bp_id},
            )
            await session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
    assert _sqlstate(exc_info.value) == "P0001"
    assert "exactly 1 matching lifecycle event" in str(exc_info.value)

    # 2. Matching expiry + lifecycle event passes deferred constraint evaluation
    exp_id, lc_exp_id = uuid.uuid4(), uuid.uuid4()
    async with session.begin_nested():
        await session.execute(
            text(
                "INSERT INTO public.credit_ledger_entries "
                "(id, credit_account_id, organization_id, billing_period_id, pool_type, entry_type, amount_credits, idempotency_key) "
                "VALUES (:id, :acct, :org, :bp, 'trial', 'expiry', 50, 'exp-ok')"
            ),
            {"id": exp_id, "acct": acct_id, "org": org_id, "bp": bp_id},
        )
        await session.execute(
            text(
                "INSERT INTO public.credit_account_lifecycle_events "
                "(id, organization_id, credit_account_id, billing_period_id, pool_type, event_type, "
                "previous_status, new_status, expired_amount, ledger_entry_id, idempotency_key, context_fingerprint, auth_key_id, actor_role) "
                "VALUES (:id, :org, :acct, :bp, 'trial', 'expired_to_closed', 'active', 'closed', 50, :le, 'lc-exp-ok', :fp, 'k1', 'aptlyst_billing')"
            ),
            {"id": lc_exp_id, "org": org_id, "acct": acct_id, "bp": bp_id, "le": exp_id, "fp": "b" * 64},
        )
        await session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
        await session.execute(text("SET CONSTRAINTS ALL DEFERRED"))

    # 3. Zero-balance lifecycle expiry requires NO ledger row
    async with session.begin_nested():
        await session.execute(
            text(
                "INSERT INTO public.credit_account_lifecycle_events "
                "(id, organization_id, credit_account_id, billing_period_id, pool_type, event_type, "
                "previous_status, new_status, expired_amount, ledger_entry_id, idempotency_key, context_fingerprint, auth_key_id, actor_role) "
                "VALUES (:id, :org, :acct, :bp, 'trial', 'expired_to_closed', 'active', 'closed', 0, NULL, 'lc-zero', :fp, 'k1', 'aptlyst_billing')"
            ),
            {"id": uuid.uuid4(), "org": org_id, "acct": acct_id, "bp": bp_id, "fp": "c" * 64},
        )
        await session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))


@pytest.mark.asyncio
async def test_pg16_cross_org_fk_and_duplicate_reversal_rejected(pg16_tx_session) -> None:
    session, _ = pg16_tx_session
    org_a, bp_a, acct_a = (uuid.uuid4() for _ in range(3))
    org_b, bp_b = (uuid.uuid4() for _ in range(2))

    await _seed_org_and_period(session, org_a, bp_a)
    await _seed_org_and_period(session, org_b, bp_b)
    await session.execute(
        text(
            "INSERT INTO public.credit_accounts (id, organization_id, billing_period_id, pool_type) "
            "VALUES (:id, :org, :bp, 'trial')"
        ),
        {"id": acct_a, "org": org_a, "bp": bp_a},
    )
    grant_id = uuid.uuid4()
    await session.execute(
        text(
            "INSERT INTO public.credit_ledger_entries "
            "(id, credit_account_id, organization_id, billing_period_id, pool_type, entry_type, amount_credits, idempotency_key) "
            "VALUES (:id, :acct, :org, :bp, 'trial', 'trial_grant', 100, 'g-a')"
        ),
        {"id": grant_id, "acct": acct_a, "org": org_a, "bp": bp_a},
    )

    # Cross-org ledger insert rejected by C.2 BEFORE INSERT validator (defense-in-depth before FK)
    with pytest.raises(DBAPIError) as cross_exc:
        async with session.begin_nested():
            await session.execute(
                text(
                    "INSERT INTO public.credit_ledger_entries "
                    "(id, credit_account_id, organization_id, billing_period_id, pool_type, entry_type, amount_credits, idempotency_key) "
                    "VALUES (:id, :acct, :org_b, :bp_b, 'trial', 'trial_grant', 10, 'cross-org')"
                ),
                {"id": uuid.uuid4(), "acct": acct_a, "org_b": org_b, "bp_b": bp_b},
            )
    assert "Credit account identity not found" in str(cross_exc.value)

    # First reversal succeeds; add 100 more so second reversal passes balance check
    # and is rejected specifically by uq_credit_ledger_single_reversal.
    async with session.begin_nested():
        await session.execute(
            text(
                "INSERT INTO public.credit_ledger_entries "
                "(id, credit_account_id, organization_id, billing_period_id, pool_type, entry_type, "
                "amount_credits, idempotency_key, reverses_entry_id) "
                "VALUES (:id, :acct, :org, :bp, 'trial', 'reversal', 100, 'rev-1', :tgt)"
            ),
            {"id": uuid.uuid4(), "acct": acct_a, "org": org_a, "bp": bp_a, "tgt": grant_id},
        )
    await session.execute(
        text(
            "INSERT INTO public.credit_ledger_entries "
            "(id, credit_account_id, organization_id, billing_period_id, pool_type, entry_type, amount_credits, idempotency_key) "
            "VALUES (:id, :acct, :org, :bp, 'trial', 'trial_grant', 100, 'g-a-buf')"
        ),
        {"id": uuid.uuid4(), "acct": acct_a, "org": org_a, "bp": bp_a},
    )

    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            await session.execute(
                text(
                    "INSERT INTO public.credit_ledger_entries "
                    "(id, credit_account_id, organization_id, billing_period_id, pool_type, entry_type, "
                    "amount_credits, idempotency_key, reverses_entry_id) "
                    "VALUES (:id, :acct, :org, :bp, 'trial', 'reversal', 100, 'rev-2', :tgt)"
                ),
                {"id": uuid.uuid4(), "acct": acct_a, "org": org_a, "bp": bp_a, "tgt": grant_id},
            )
