"""Typed async RPC client for the 11 `billing_ledger.*` PostgreSQL RPCs.

Features:
- Separate runtime (`aptlyst_app`), billing-admin (`aptlyst_billing`), and read
  execution scopes via distinct session factories.
- Exact SQL signatures and parameter ordering matching migration `f9a0b1c2d3e8`.
- Full-transaction retry for `40001`, `40P01`, and `IDEMPOTENCY_SNAPSHOT_RETRY`
  (max 4 attempts, full jitter `random(0, min(400, 25 * 2^(attempt-1)))` ms,
  never sleeps while holding locks or open transactions).
- Strict constraint-name inspection for `23505` (only approved idempotency
  constraints map to `CreditLedgerIdempotencyConflictError`; unrelated unique
  violations map to `CreditLedgerUniqueViolationError`).
- Pydantic response validation and sanitized error/log reporting (zero secrets
  or complete signed tokens ever logged).
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import logging
import random
from typing import Any, AsyncIterator, Callable, TypeVar
import uuid

from pydantic import BaseModel, ValidationError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.billing.credit_ledger.contract import (
    APPROVED_IDEMPOTENCY_CONSTRAINTS,
    BASE_RETRY_DELAY_MS,
    CreditAccountRecord,
    CreditLedgerAuthError,
    CreditLedgerError,
    CreditLedgerIdempotencyConflictError,
    CreditLedgerInvariantError,
    CreditLedgerNotFoundError,
    CreditLedgerPermissionError,
    CreditLedgerResponseError,
    CreditLedgerTransientContentionError,
    CreditLedgerUniqueViolationError,
    CreditLedgerValidationError,
    IDEMPOTENCY_SNAPSHOT_RETRY_MARKER,
    MAX_DISCOVERY_LIMIT,
    MAX_DISCOVERY_OFFSET,
    MAX_PAGE_LIMIT,
    MAX_PAGE_OFFSET,
    MAX_RETRY_ATTEMPTS,
    MAX_RETRY_DELAY_MS,
    MIN_DISCOVERY_LIMIT,
    MIN_DISCOVERY_OFFSET,
    MIN_PAGE_LIMIT,
    MIN_PAGE_OFFSET,
    RETRYABLE_SQLSTATES,
    CreditLedgerEntryRecord,
    CreditLedgerReversalRecord,
    CreditLifecycleEventRecord,
    VerifiedTenantContext,
)
from app.services.billing.credit_ledger.signer import (
    CreditLedgerTokenSigner,
    redact_token,
)

logger = logging.getLogger(__name__)

TModel = TypeVar("TModel", bound=BaseModel)
SessionFactory = Callable[[], Any]


def compute_retry_delay_ms(
    attempt: int,
    *,
    rng_uniform: Callable[[float, float], float] = random.uniform,
) -> float:
    """Compute Stage 3C.1.2A.15 full-jitter backoff in milliseconds for attempt >= 1."""
    cap = min(MAX_RETRY_DELAY_MS, BASE_RETRY_DELAY_MS * (2 ** (attempt - 1)))
    return float(rng_uniform(0.0, cap))


def _extract_pg_diagnostics(exc: BaseException) -> tuple[str | None, str | None, str]:
    orig = getattr(exc, "orig", exc)
    sqlstate = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    constraint = getattr(orig, "constraint_name", None)
    diag = getattr(orig, "diag", None)
    if constraint is None and diag is not None:
        constraint = getattr(diag, "constraint_name", None)
    msg = str(orig) if orig is not None else str(exc)
    return (
        str(sqlstate) if sqlstate is not None else None,
        str(constraint) if constraint is not None else None,
        msg,
    )


def _sanitize_pg_message(message: str) -> str:
    """Strip any accidental token-like strings from PostgreSQL error text."""
    # Keep concise first line only to avoid leaking query parameters or tokens.
    first_line = message.splitlines()[0] if message else "Database operation failed."
    if "v1." in first_line:
        return "Billing RPC failed (sensitive token data redacted)."
    return first_line[:240]


def is_retryable_db_error(exc: DBAPIError) -> tuple[bool, str | None]:
    sqlstate, _, msg = _extract_pg_diagnostics(exc)
    if sqlstate in RETRYABLE_SQLSTATES:
        return True, sqlstate
    if IDEMPOTENCY_SNAPSHOT_RETRY_MARKER in msg:
        return True, sqlstate or "P0001"
    return False, sqlstate


def classify_pg_error(exc: DBAPIError, *, request_id: str | None = None) -> CreditLedgerError:
    """Map PostgreSQL DBAPIError to an explicit sanitized application exception."""
    sqlstate, constraint, raw_msg = _extract_pg_diagnostics(exc)
    safe_msg = _sanitize_pg_message(raw_msg)
    lower = safe_msg.lower()

    if sqlstate == "42501":
        return CreditLedgerPermissionError(
            safe_msg, sqlstate=sqlstate, request_id=request_id
        )
    if sqlstate == "23505":
        if constraint in APPROVED_IDEMPOTENCY_CONSTRAINTS:
            return CreditLedgerIdempotencyConflictError(
                f"Idempotency constraint conflict ({constraint}).",
                sqlstate=sqlstate,
                request_id=request_id,
            )
        return CreditLedgerUniqueViolationError(
            f"Unique constraint violation ({constraint or 'unknown'}).",
            sqlstate=sqlstate,
            request_id=request_id,
        )
    if sqlstate == "23514":
        return CreditLedgerInvariantError(
            safe_msg, sqlstate=sqlstate, request_id=request_id
        )
    if sqlstate in RETRYABLE_SQLSTATES or IDEMPOTENCY_SNAPSHOT_RETRY_MARKER in raw_msg:
        return CreditLedgerTransientContentionError(
            safe_msg, sqlstate=sqlstate, request_id=request_id
        )
    if sqlstate == "P0001":
        if any(k in lower for k in ("auth", "token", "signature", "expired", "lifetime", "base64url", "key unavailable", "claim mismatch")):
            return CreditLedgerAuthError(safe_msg, sqlstate=sqlstate, request_id=request_id)
        if "idempotency" in lower:
            return CreditLedgerIdempotencyConflictError(
                safe_msg, sqlstate=sqlstate, request_id=request_id
            )
        if "not found" in lower:
            return CreditLedgerNotFoundError(safe_msg, sqlstate=sqlstate, request_id=request_id)
        if any(k in lower for k in ("pagination", "invalid", "required")):
            return CreditLedgerValidationError(safe_msg, sqlstate=sqlstate, request_id=request_id)
        return CreditLedgerInvariantError(safe_msg, sqlstate=sqlstate, request_id=request_id)

    return CreditLedgerError(safe_msg, sqlstate=sqlstate, request_id=request_id)


def _validate_row(row_mapping: Any, model_cls: type[TModel], *, request_id: str | None) -> TModel:
    if row_mapping is None:
        raise CreditLedgerResponseError(
            f"Expected {model_cls.__name__} row from RPC, got None.",
            request_id=request_id,
        )
    try:
        return model_cls.model_validate(dict(row_mapping))
    except (TypeError, ValueError, ValidationError) as exc:
        raise CreditLedgerResponseError(
            f"Invalid {model_cls.__name__} response payload from RPC.",
            request_id=request_id,
        ) from exc


class CreditLedgerRPCClient:
    """Typed async client for all 11 `billing_ledger.*` SQL RPCs.

    Pass separate `runtime_session_factory` (connected as `aptlyst_app`) and
    `billing_session_factory` (connected as `aptlyst_billing`) to enforce
    runtime/billing privilege separation at the database connection layer.
    """

    def __init__(
        self,
        *,
        signer: CreditLedgerTokenSigner,
        runtime_session_factory: SessionFactory | None = None,
        billing_session_factory: SessionFactory | None = None,
        read_session_factory: SessionFactory | None = None,
        max_attempts: int = MAX_RETRY_ATTEMPTS,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
        rng_uniform: Callable[[float, float], float] = random.uniform,
    ) -> None:
        if not (1 <= max_attempts <= MAX_RETRY_ATTEMPTS):
            raise CreditLedgerValidationError(
                f"max_attempts must be within 1..{MAX_RETRY_ATTEMPTS}."
            )
        self._signer = signer
        self._runtime_session_factory = runtime_session_factory
        self._billing_session_factory = billing_session_factory
        self._read_session_factory = read_session_factory or runtime_session_factory or billing_session_factory
        self._max_attempts = max_attempts
        self._sleep_fn = sleep_fn
        self._rng_uniform = rng_uniform

    @asynccontextmanager
    async def _open_session(self, factory: SessionFactory | None, scope: str) -> AsyncIterator[AsyncSession]:
        if factory is None:
            raise CreditLedgerPermissionError(
                f"No database session factory configured for '{scope}' RPC scope."
            )
        ctx = factory()
        async with ctx as session:
            yield session

    async def _execute_with_retry(
        self,
        *,
        scope: str,
        factory: SessionFactory | None,
        op_name: str,
        request_id: str | None,
        fn: Callable[[AsyncSession], Any],
    ) -> Any:
        last_sqlstate: str | None = None
        for attempt in range(1, self._max_attempts + 1):
            try:
                async with self._open_session(factory, scope) as session:
                    result = await fn(session)
                    await session.commit()
                    return result
            except CreditLedgerError:
                raise
            except DBAPIError as exc:
                retryable, sqlstate = is_retryable_db_error(exc)
                last_sqlstate = sqlstate
                if not retryable:
                    raise classify_pg_error(exc, request_id=request_id) from exc
                if attempt >= self._max_attempts:
                    logger.warning(
                        "credit_ledger.retry_exhausted op=%s scope=%s attempts=%d sqlstate=%s request_id=%s",
                        op_name, scope, attempt, last_sqlstate, request_id,
                    )
                    raise CreditLedgerTransientContentionError(
                        attempts=attempt,
                        sqlstate=last_sqlstate,
                        request_id=request_id,
                    ) from exc
                # Backoff strictly OUTSIDE transaction/locks.
                delay_ms = compute_retry_delay_ms(attempt, rng_uniform=self._rng_uniform)
                logger.info(
                    "credit_ledger.retry op=%s scope=%s attempt=%d delay_ms=%.1f sqlstate=%s request_id=%s",
                    op_name, scope, attempt, delay_ms, last_sqlstate, request_id,
                )
                await self._sleep_fn(delay_ms / 1000.0)
        raise CreditLedgerTransientContentionError(
            attempts=self._max_attempts,
            sqlstate=last_sqlstate,
            request_id=request_id,
        )

    async def _call_runtime_ledger_rpc(
        self,
        *,
        op: str,
        fn_name: str,
        tenant: VerifiedTenantContext,
        credit_account_id: uuid.UUID,
        billing_period_id: uuid.UUID,
        pool_type: str,
        amount_credits: int,
        idempotency_key: str,
        generation_task_id: uuid.UUID | None,
        provider: str,
        model_name: str,
        conversion_version: str,
        ttl_seconds: int | None = None,
    ) -> CreditLedgerEntryRecord:
        async def _run(session: AsyncSession) -> CreditLedgerEntryRecord:
            # Mint fresh short-lived token per attempt so retries never expire mid-backoff.
            token = self._signer.sign_runtime_token(
                tenant=tenant,
                operation=op,
                credit_account_id=credit_account_id,
                billing_period_id=billing_period_id,
                pool_type=pool_type,
                amount_credits=amount_credits,
                idempotency_key=idempotency_key,
                generation_task_id=generation_task_id,
                provider=provider,
                model_name=model_name,
                conversion_version=conversion_version,
                ttl_seconds=ttl_seconds,
            )
            logger.debug(
                "credit_ledger.rpc op=%s token=%s org=%s request_id=%s",
                fn_name, redact_token(token), tenant.organization_id, tenant.request_id,
            )
            res = await session.execute(
                text(
                    f"SELECT * FROM billing_ledger.{fn_name}("
                    ":p_organization_id, :p_credit_account_id, :p_billing_period_id, "
                    ":p_pool_type, :p_amount_credits, :p_idempotency_key, "
                    ":p_generation_task_id, :p_provider, :p_model_name, "
                    ":p_conversion_version, :p_auth_token)"
                ),
                {
                    "p_organization_id": tenant.organization_id,
                    "p_credit_account_id": credit_account_id,
                    "p_billing_period_id": billing_period_id,
                    "p_pool_type": pool_type,
                    "p_amount_credits": amount_credits,
                    "p_idempotency_key": idempotency_key,
                    "p_generation_task_id": generation_task_id,
                    "p_provider": provider,
                    "p_model_name": model_name,
                    "p_conversion_version": conversion_version,
                    "p_auth_token": token,
                },
            )
            row = res.mappings().one_or_none()
            return _validate_row(row, CreditLedgerEntryRecord, request_id=tenant.request_id)

        return await self._execute_with_retry(
            scope="runtime",
            factory=self._runtime_session_factory,
            op_name=fn_name,
            request_id=tenant.request_id,
            fn=_run,
        )

    # ------------------------------------------------------------------
    # Runtime RPCs (1–4) — require `aptlyst_app` session & runtime key
    # ------------------------------------------------------------------
    async def reserve_credits(self, **kwargs: Any) -> CreditLedgerEntryRecord:
        return await self._call_runtime_ledger_rpc(op="reserve", fn_name="reserve_credits", **kwargs)

    async def consume_credits(self, **kwargs: Any) -> CreditLedgerEntryRecord:
        return await self._call_runtime_ledger_rpc(op="consume", fn_name="consume_credits", **kwargs)

    async def release_credits(self, **kwargs: Any) -> CreditLedgerEntryRecord:
        return await self._call_runtime_ledger_rpc(op="release", fn_name="release_credits", **kwargs)

    async def record_overrun(self, **kwargs: Any) -> CreditLedgerEntryRecord:
        return await self._call_runtime_ledger_rpc(op="overrun", fn_name="record_overrun", **kwargs)

    # ------------------------------------------------------------------
    # Billing/admin RPCs (5–9) — require `aptlyst_billing` session & admin key
    # ------------------------------------------------------------------
    async def provision_credit_account(
        self,
        *,
        tenant: VerifiedTenantContext,
        billing_period_id: uuid.UUID,
        pool_type: str,
        idempotency_key: str,
        actor_user_id: uuid.UUID,
        ttl_seconds: int | None = None,
    ) -> CreditAccountRecord:
        async def _run(session: AsyncSession) -> CreditAccountRecord:
            token = self._signer.sign_admin_token(
                tenant=tenant,
                operation="provision",
                billing_period_id=billing_period_id,
                pool_type=pool_type,
                idempotency_key=idempotency_key,
                actor_user_id=actor_user_id,
                ttl_seconds=ttl_seconds,
            )
            res = await session.execute(
                text(
                    "SELECT * FROM billing_ledger.provision_credit_account("
                    ":p_organization_id, :p_billing_period_id, :p_pool_type, "
                    ":p_idempotency_key, :p_actor_user_id, :p_auth_token)"
                ),
                {
                    "p_organization_id": tenant.organization_id,
                    "p_billing_period_id": billing_period_id,
                    "p_pool_type": pool_type,
                    "p_idempotency_key": idempotency_key,
                    "p_actor_user_id": actor_user_id,
                    "p_auth_token": token,
                },
            )
            return _validate_row(res.mappings().one_or_none(), CreditAccountRecord, request_id=tenant.request_id)

        return await self._execute_with_retry(
            scope="billing",
            factory=self._billing_session_factory,
            op_name="provision_credit_account",
            request_id=tenant.request_id,
            fn=_run,
        )

    async def _call_grant_rpc(
        self,
        *,
        op: str,
        fn_name: str,
        tenant: VerifiedTenantContext,
        credit_account_id: uuid.UUID,
        billing_period_id: uuid.UUID,
        pool_type: str,
        amount_credits: int,
        idempotency_key: str,
        reason: str,
        actor_user_id: uuid.UUID,
        ttl_seconds: int | None = None,
    ) -> CreditLedgerEntryRecord:
        async def _run(session: AsyncSession) -> CreditLedgerEntryRecord:
            token = self._signer.sign_admin_token(
                tenant=tenant,
                operation=op,
                credit_account_id=credit_account_id,
                billing_period_id=billing_period_id,
                pool_type=pool_type,
                amount_credits=amount_credits,
                idempotency_key=idempotency_key,
                reason=reason,
                actor_user_id=actor_user_id,
                ttl_seconds=ttl_seconds,
            )
            res = await session.execute(
                text(
                    f"SELECT * FROM billing_ledger.{fn_name}("
                    ":p_organization_id, :p_credit_account_id, :p_billing_period_id, "
                    ":p_pool_type, :p_amount_credits, :p_idempotency_key, "
                    ":p_reason, :p_actor_user_id, :p_auth_token)"
                ),
                {
                    "p_organization_id": tenant.organization_id,
                    "p_credit_account_id": credit_account_id,
                    "p_billing_period_id": billing_period_id,
                    "p_pool_type": pool_type,
                    "p_amount_credits": amount_credits,
                    "p_idempotency_key": idempotency_key,
                    "p_reason": reason,
                    "p_actor_user_id": actor_user_id,
                    "p_auth_token": token,
                },
            )
            return _validate_row(res.mappings().one_or_none(), CreditLedgerEntryRecord, request_id=tenant.request_id)

        return await self._execute_with_retry(
            scope="billing",
            factory=self._billing_session_factory,
            op_name=fn_name,
            request_id=tenant.request_id,
            fn=_run,
        )

    async def grant_trial_credits(self, **kwargs: Any) -> CreditLedgerEntryRecord:
        return await self._call_grant_rpc(op="trial_grant", fn_name="grant_trial_credits", **kwargs)

    async def grant_renewal_credits(self, **kwargs: Any) -> CreditLedgerEntryRecord:
        return await self._call_grant_rpc(op="renewal_grant", fn_name="grant_renewal_credits", **kwargs)

    async def expire_credit_account(
        self,
        *,
        tenant: VerifiedTenantContext,
        credit_account_id: uuid.UUID,
        billing_period_id: uuid.UUID,
        pool_type: str,
        idempotency_key: str,
        actor_user_id: uuid.UUID,
        ttl_seconds: int | None = None,
    ) -> CreditLifecycleEventRecord:
        async def _run(session: AsyncSession) -> CreditLifecycleEventRecord:
            token = self._signer.sign_admin_token(
                tenant=tenant,
                operation="expiry",
                credit_account_id=credit_account_id,
                billing_period_id=billing_period_id,
                pool_type=pool_type,
                idempotency_key=idempotency_key,
                actor_user_id=actor_user_id,
                ttl_seconds=ttl_seconds,
            )
            res = await session.execute(
                text(
                    "SELECT * FROM billing_ledger.expire_credit_account("
                    ":p_organization_id, :p_credit_account_id, :p_billing_period_id, "
                    ":p_pool_type, :p_idempotency_key, :p_actor_user_id, :p_auth_token)"
                ),
                {
                    "p_organization_id": tenant.organization_id,
                    "p_credit_account_id": credit_account_id,
                    "p_billing_period_id": billing_period_id,
                    "p_pool_type": pool_type,
                    "p_idempotency_key": idempotency_key,
                    "p_actor_user_id": actor_user_id,
                    "p_auth_token": token,
                },
            )
            return _validate_row(res.mappings().one_or_none(), CreditLifecycleEventRecord, request_id=tenant.request_id)

        return await self._execute_with_retry(
            scope="billing",
            factory=self._billing_session_factory,
            op_name="expire_credit_account",
            request_id=tenant.request_id,
            fn=_run,
        )

    async def expire_inactive_purchased_account(
        self,
        *,
        tenant: VerifiedTenantContext,
        subscription_id: uuid.UUID,
        credit_account_id: uuid.UUID,
        billing_period_id: uuid.UUID,
        idempotency_key: str,
        actor_user_id: uuid.UUID,
        ttl_seconds: int | None = None,
    ) -> CreditLifecycleEventRecord:
        """Atomically verify subscription inactivity + 10d deadline and expire a purchased account."""
        async def _run(session: AsyncSession) -> CreditLifecycleEventRecord:
            token = self._signer.sign_admin_token(
                tenant=tenant,
                operation="expiry",
                credit_account_id=credit_account_id,
                billing_period_id=billing_period_id,
                pool_type="purchased",
                idempotency_key=idempotency_key,
                actor_user_id=actor_user_id,
                ttl_seconds=ttl_seconds,
            )
            res = await session.execute(
                text(
                    "SELECT * FROM billing_ledger.expire_inactive_purchased_account("
                    ":p_organization_id, :p_subscription_id, :p_credit_account_id, "
                    ":p_billing_period_id, :p_idempotency_key, :p_actor_user_id, :p_auth_token)"
                ),
                {
                    "p_organization_id": tenant.organization_id,
                    "p_subscription_id": subscription_id,
                    "p_credit_account_id": credit_account_id,
                    "p_billing_period_id": billing_period_id,
                    "p_idempotency_key": idempotency_key,
                    "p_actor_user_id": actor_user_id,
                    "p_auth_token": token,
                },
            )
            return _validate_row(res.mappings().one_or_none(), CreditLifecycleEventRecord, request_id=tenant.request_id)

        return await self._execute_with_retry(
            scope="billing",
            factory=self._billing_session_factory,
            op_name="expire_inactive_purchased_account",
            request_id=tenant.request_id,
            fn=_run,
        )

    async def reverse_ledger_entry(
        self,
        *,
        tenant: VerifiedTenantContext,
        credit_account_id: uuid.UUID,
        billing_period_id: uuid.UUID,
        pool_type: str,
        reverses_entry_id: uuid.UUID,
        idempotency_key: str,
        reason: str,
        actor_user_id: uuid.UUID,
        ttl_seconds: int | None = None,
    ) -> CreditLedgerEntryRecord:
        async def _run(session: AsyncSession) -> CreditLedgerEntryRecord:
            token = self._signer.sign_admin_token(
                tenant=tenant,
                operation="reversal",
                credit_account_id=credit_account_id,
                billing_period_id=billing_period_id,
                pool_type=pool_type,
                reverses_entry_id=reverses_entry_id,
                idempotency_key=idempotency_key,
                reason=reason,
                actor_user_id=actor_user_id,
                ttl_seconds=ttl_seconds,
            )
            res = await session.execute(
                text(
                    "SELECT * FROM billing_ledger.reverse_ledger_entry("
                    ":p_organization_id, :p_credit_account_id, :p_billing_period_id, "
                    ":p_pool_type, :p_reverses_entry_id, :p_idempotency_key, "
                    ":p_reason, :p_actor_user_id, :p_auth_token)"
                ),
                {
                    "p_organization_id": tenant.organization_id,
                    "p_credit_account_id": credit_account_id,
                    "p_billing_period_id": billing_period_id,
                    "p_pool_type": pool_type,
                    "p_reverses_entry_id": reverses_entry_id,
                    "p_idempotency_key": idempotency_key,
                    "p_reason": reason,
                    "p_actor_user_id": actor_user_id,
                    "p_auth_token": token,
                },
            )
            return _validate_row(res.mappings().one_or_none(), CreditLedgerEntryRecord, request_id=tenant.request_id)

        return await self._execute_with_retry(
            scope="billing",
            factory=self._billing_session_factory,
            op_name="reverse_ledger_entry",
            request_id=tenant.request_id,
            fn=_run,
        )

    async def apply_credit_reversal(
        self,
        *,
        tenant: VerifiedTenantContext,
        credit_account_id: uuid.UUID,
        billing_period_id: uuid.UUID,
        pool_type: str,
        original_entry_id: uuid.UUID,
        requested_amount_credits: int,
        idempotency_key: str,
        reason: str,
        actor_user_id: uuid.UUID,
        approval_id: uuid.UUID | None = None,
        ttl_seconds: int | None = None,
    ) -> CreditLedgerReversalRecord:
        """Apply a full or partial balance-updating credit reversal (Stage F.6.3)."""
        if (
            isinstance(requested_amount_credits, bool)
            or not isinstance(requested_amount_credits, int)
            or requested_amount_credits <= 0
        ):
            raise CreditLedgerValidationError(
                "requested_amount_credits must be a strictly positive integer.",
                request_id=tenant.request_id,
            )

        async def _run(session: AsyncSession) -> CreditLedgerReversalRecord:
            token = self._signer.sign_admin_token(
                tenant=tenant,
                operation="reversal",
                credit_account_id=credit_account_id,
                billing_period_id=billing_period_id,
                pool_type=pool_type,
                amount_credits=requested_amount_credits,
                reverses_entry_id=original_entry_id,
                idempotency_key=idempotency_key,
                reason=reason,
                actor_user_id=actor_user_id,
                ttl_seconds=ttl_seconds,
            )
            res = await session.execute(
                text(
                    "SELECT * FROM billing_ledger.apply_credit_reversal("
                    ":p_organization_id, :p_credit_account_id, :p_billing_period_id, "
                    ":p_pool_type, :p_original_entry_id, :p_requested_amount, "
                    ":p_idempotency_key, :p_reason, :p_actor_user_id, "
                    ":p_approval_id, :p_auth_token)"
                ),
                {
                    "p_organization_id": tenant.organization_id,
                    "p_credit_account_id": credit_account_id,
                    "p_billing_period_id": billing_period_id,
                    "p_pool_type": pool_type,
                    "p_original_entry_id": original_entry_id,
                    "p_requested_amount": requested_amount_credits,
                    "p_idempotency_key": idempotency_key,
                    "p_reason": reason,
                    "p_actor_user_id": actor_user_id,
                    "p_approval_id": approval_id,
                    "p_auth_token": token,
                },
            )
            return _validate_row(
                res.mappings().one_or_none(),
                CreditLedgerReversalRecord,
                request_id=tenant.request_id,
            )

        return await self._execute_with_retry(
            scope="billing",
            factory=self._billing_session_factory,
            op_name="apply_credit_reversal",
            request_id=tenant.request_id,
            fn=_run,
        )

    # ------------------------------------------------------------------
    # Read RPCs (10–11) — bounded pagination (1..1000, 0..100000)
    # ------------------------------------------------------------------
    async def _call_read_rpc(
        self,
        *,
        op: str,
        fn_name: str,
        model_cls: type[TModel],
        tenant: VerifiedTenantContext,
        credit_account_id: uuid.UUID,
        billing_period_id: uuid.UUID,
        pool_type: str,
        limit: int,
        offset: int,
        ttl_seconds: int | None = None,
    ) -> list[TModel]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < MIN_PAGE_LIMIT or limit > MAX_PAGE_LIMIT:
            raise CreditLedgerValidationError(
                f"limit must be within {MIN_PAGE_LIMIT}..{MAX_PAGE_LIMIT}.",
                request_id=tenant.request_id,
            )
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < MIN_PAGE_OFFSET or offset > MAX_PAGE_OFFSET:
            raise CreditLedgerValidationError(
                f"offset must be within {MIN_PAGE_OFFSET}..{MAX_PAGE_OFFSET}.",
                request_id=tenant.request_id,
            )

        async def _run(session: AsyncSession) -> list[TModel]:
            token = self._signer.sign_read_token(
                tenant=tenant,
                operation=op,
                credit_account_id=credit_account_id,
                billing_period_id=billing_period_id,
                pool_type=pool_type,
                limit=limit,
                offset=offset,
                ttl_seconds=ttl_seconds,
            )
            res = await session.execute(
                text(
                    f"SELECT * FROM billing_ledger.{fn_name}("
                    ":p_organization_id, :p_credit_account_id, :p_billing_period_id, "
                    ":p_pool_type, :p_limit, :p_offset, :p_auth_token)"
                ),
                {
                    "p_organization_id": tenant.organization_id,
                    "p_credit_account_id": credit_account_id,
                    "p_billing_period_id": billing_period_id,
                    "p_pool_type": pool_type,
                    "p_limit": limit,
                    "p_offset": offset,
                    "p_auth_token": token,
                },
            )
            return [_validate_row(r, model_cls, request_id=tenant.request_id) for r in res.mappings().all()]

        return await self._execute_with_retry(
            scope="read",
            factory=self._read_session_factory,
            op_name=fn_name,
            request_id=tenant.request_id,
            fn=_run,
        )

    async def list_credit_ledger_entries(self, **kwargs: Any) -> list[CreditLedgerEntryRecord]:
        return await self._call_read_rpc(
            op="list_ledger",
            fn_name="list_credit_ledger_entries",
            model_cls=CreditLedgerEntryRecord,
            **kwargs,
        )

    async def list_credit_lifecycle_events(self, **kwargs: Any) -> list[CreditLifecycleEventRecord]:
        return await self._call_read_rpc(
            op="list_lifecycle",
            fn_name="list_credit_lifecycle_events",
            model_cls=CreditLifecycleEventRecord,
            **kwargs,
        )

    async def list_credit_accounts(
        self,
        *,
        tenant: VerifiedTenantContext,
        billing_period_id: uuid.UUID,
        pool_type: str | None = None,
        limit: int = 20,
        offset: int = 0,
        ttl_seconds: int | None = None,
    ) -> list[CreditAccountRecord]:
        """Discover credit accounts for `(tenant.organization_id, billing_period_id)`."""
        if not isinstance(billing_period_id, uuid.UUID):
            raise CreditLedgerValidationError(
                "billing_period_id must be a UUID.",
                request_id=tenant.request_id,
            )
        if pool_type is not None and (not isinstance(pool_type, str) or not pool_type.strip()):
            raise CreditLedgerValidationError(
                "pool_type must be a non-empty string when provided.",
                request_id=tenant.request_id,
            )
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or limit < MIN_DISCOVERY_LIMIT
            or limit > MAX_DISCOVERY_LIMIT
        ):
            raise CreditLedgerValidationError(
                f"limit must be within {MIN_DISCOVERY_LIMIT}..{MAX_DISCOVERY_LIMIT}.",
                request_id=tenant.request_id,
            )
        if (
            isinstance(offset, bool)
            or not isinstance(offset, int)
            or offset < MIN_DISCOVERY_OFFSET
            or offset > MAX_DISCOVERY_OFFSET
        ):
            raise CreditLedgerValidationError(
                f"offset must be within {MIN_DISCOVERY_OFFSET}..{MAX_DISCOVERY_OFFSET}.",
                request_id=tenant.request_id,
            )

        async def _run(session: AsyncSession) -> list[CreditAccountRecord]:
            token = self._signer.sign_account_discovery_token(
                tenant=tenant,
                billing_period_id=billing_period_id,
                pool_type=pool_type,
                limit=limit,
                offset=offset,
                ttl_seconds=ttl_seconds,
            )
            logger.debug(
                "credit_ledger.rpc op=list_credit_accounts token=%s org=%s request_id=%s",
                redact_token(token),
                tenant.organization_id,
                tenant.request_id,
            )
            res = await session.execute(
                text(
                    "SELECT * FROM billing_ledger.list_credit_accounts("
                    ":p_organization_id, :p_billing_period_id, :p_pool_type, "
                    ":p_limit, :p_offset, :p_auth_token)"
                ),
                {
                    "p_organization_id": tenant.organization_id,
                    "p_billing_period_id": billing_period_id,
                    "p_pool_type": pool_type,
                    "p_limit": limit,
                    "p_offset": offset,
                    "p_auth_token": token,
                },
            )
            return [
                _validate_row(r, CreditAccountRecord, request_id=tenant.request_id)
                for r in res.mappings().all()
            ]

        return await self._execute_with_retry(
            scope="read",
            factory=self._read_session_factory,
            op_name="list_credit_accounts",
            request_id=tenant.request_id,
            fn=_run,
        )
