from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager

from sqlalchemy import pool
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings

AsyncSessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]

connect_args = {}
if "asyncpg" in settings.database_url:
    # Disable prepared statement caching when using PgBouncer / Supabase pooler
    connect_args["statement_cache_size"] = 0
    connect_args["prepared_statement_cache_size"] = 0

engine = create_async_engine(
    settings.database_url,
    echo=False,
    connect_args=connect_args,
    poolclass=pool.NullPool,
)

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency that yields an async database session."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise


async def get_session_factory() -> AsyncSessionFactory:
    """FastAPI dependency returning an independent AsyncSession context-manager factory."""
    return AsyncSessionLocal


def _build_scoped_session_factory(raw_url: str, *, role_label: str) -> AsyncSessionFactory:
    """Build an isolated async session factory for a least-privilege database role.

    Fails closed when disabled or unconfigured — never falls back to the primary engine.
    """
    if not settings.credit_ledger_enabled:
        raise RuntimeError(
            f"Credit ledger is disabled (credit_ledger_enabled=False); "
            f"refusing to initialize '{role_label}' session factory."
        )
    clean_url = (raw_url or "").strip()
    if not clean_url:
        raise RuntimeError(
            f"Missing dedicated database URL for '{role_label}' credit ledger role; "
            "refusing to fall back to the primary database connection."
        )
    scoped_connect_args: dict[str, int] = {}
    if "asyncpg" in clean_url:
        scoped_connect_args["statement_cache_size"] = 0
        scoped_connect_args["prepared_statement_cache_size"] = 0
    scoped_engine = create_async_engine(
        clean_url,
        echo=False,
        connect_args=scoped_connect_args,
        poolclass=pool.NullPool,
    )
    return async_sessionmaker(
        bind=scoped_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )


def get_credit_ledger_runtime_session_factory() -> AsyncSessionFactory:
    """Return a session factory scoped to `aptlyst_app` (fails closed when unconfigured)."""
    return _build_scoped_session_factory(
        settings.credit_ledger_runtime_database_url.get_secret_value(),
        role_label="aptlyst_app",
    )


def get_credit_ledger_billing_session_factory() -> AsyncSessionFactory:
    """Return a session factory scoped to `aptlyst_billing` (fails closed when unconfigured)."""
    return _build_scoped_session_factory(
        settings.credit_ledger_billing_database_url.get_secret_value(),
        role_label="aptlyst_billing",
    )
