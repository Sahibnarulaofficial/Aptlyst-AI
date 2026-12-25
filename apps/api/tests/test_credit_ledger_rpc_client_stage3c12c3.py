"""Unit tests for the Stage 3C.1.2C.3 typed Credit Ledger RPC client."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import logging
import secrets
import uuid

import pytest
from sqlalchemy.exc import DBAPIError

from app.services.billing.credit_ledger import (
    AUDIENCE_ADMIN,
    AUDIENCE_READ,
    AUDIENCE_RUNTIME,
    CreditLedgerAuthError,
    CreditLedgerErrorCode,
    CreditLedgerIdempotencyConflictError,
    CreditLedgerInvariantError,
    CreditLedgerNotFoundError,
    CreditLedgerPermissionError,
    CreditLedgerRPCClient,
    CreditLedgerResponseError,
    CreditLedgerTokenSigner,
    CreditLedgerTransientContentionError,
    CreditLedgerUniqueViolationError,
    CreditLedgerValidationError,
    HMACKeyEntry,
    HMACKeyring,
    VerifiedTenantContext,
    classify_pg_error,
    compute_retry_delay_ms,
)

NOW_EPOCH = 1_800_000_000.0
NOW_DT = datetime.fromtimestamp(NOW_EPOCH, tz=timezone.utc)


def _signer() -> CreditLedgerTokenSigner:
    kr = HMACKeyring([
        HMACKeyEntry("rt_1", AUDIENCE_RUNTIME, secrets.token_bytes(32), "active", NOW_DT - timedelta(hours=1)),
        HMACKeyEntry("ad_1", AUDIENCE_ADMIN, secrets.token_bytes(32), "active", NOW_DT - timedelta(hours=1)),
        HMACKeyEntry("rd_1", AUDIENCE_READ, secrets.token_bytes(32), "active", NOW_DT - timedelta(hours=1)),
    ])
    return CreditLedgerTokenSigner(kr, clock_fn=lambda: NOW_EPOCH)


def _tenant(org_id: uuid.UUID | None = None) -> VerifiedTenantContext:
    return VerifiedTenantContext(
        organization_id=org_id or uuid.uuid4(),
        source="system_billing",
        request_id="req-trace-42",
    )


class _FakeOrig(Exception):
    def __init__(self, msg: str, *, sqlstate: str | None = None, constraint_name: str | None = None):
        super().__init__(msg)
        self.sqlstate = sqlstate
        self.constraint_name = constraint_name


def _dbapi_err(msg: str, *, sqlstate: str | None = None, constraint: str | None = None) -> DBAPIError:
    return DBAPIError("SELECT 1", {}, _FakeOrig(msg, sqlstate=sqlstate, constraint_name=constraint))


class _FakeResult:
    def __init__(self, rows: list[dict]):
        self._rows = rows

    def mappings(self) -> "_FakeResult":
        return self

    def one_or_none(self) -> dict | None:
        return self._rows[0] if self._rows else None

    def all(self) -> list[dict]:
        return list(self._rows)


class _FakeSession:
    def __init__(self, outcomes: list):
        self._outcomes = outcomes
        self.calls: list[tuple[str, dict]] = []
        self.committed = False

    async def execute(self, stmt, params):
        self.calls.append((str(stmt), dict(params)))
        item = self._outcomes.pop(0)
        if isinstance(item, Exception):
            raise item
        return _FakeResult(item)

    async def commit(self):
        self.committed = True


def _factory(queue: list, recorder: list[_FakeSession]):
    @asynccontextmanager
    async def _ctx():
        sess = _FakeSession(queue)
        recorder.append(sess)
        yield sess
    return _ctx


def _ledger_row(org_id: uuid.UUID, acct_id: uuid.UUID, bp_id: uuid.UUID, entry_type: str = "reserve", amt: int = 10) -> dict:
    return {
        "id": uuid.uuid4(),
        "credit_account_id": acct_id,
        "organization_id": org_id,
        "billing_period_id": bp_id,
        "pool_type": "managed_trial",
        "entry_type": entry_type,
        "amount_credits": amt,
        "idempotency_key": "idem-1",
        "generation_task_id": None,
        "reverses_entry_id": None,
        "provider": "groq",
        "model_name": "m1",
        "conversion_version": "v1",
        "reconciliation_required": False,
        "reason": None,
        "actor_user_id": None,
        "created_at": NOW_DT,
    }


def _acct_row(org_id: uuid.UUID, acct_id: uuid.UUID, bp_id: uuid.UUID) -> dict:
    return {
        "id": acct_id,
        "organization_id": org_id,
        "billing_period_id": bp_id,
        "pool_type": "managed_trial",
        "status": "active",
        "granted_credits": 100,
        "consumed_credits": 0,
        "reserved_credits": 0,
        "expired_credits": 0,
        "absorbed_overrun_credits": 0,
        "expired_at": None,
        "expiry_idempotency_key": None,
        "created_at": NOW_DT,
        "updated_at": NOW_DT,
    }


def _lifecycle_row(org_id: uuid.UUID, acct_id: uuid.UUID, bp_id: uuid.UUID) -> dict:
    return {
        "id": uuid.uuid4(),
        "organization_id": org_id,
        "credit_account_id": acct_id,
        "billing_period_id": bp_id,
        "pool_type": "managed_trial",
        "event_type": "expired_to_closed",
        "previous_status": "active",
        "new_status": "closed",
        "expired_amount": 0,
        "ledger_entry_id": None,
        "idempotency_key": "exp-1",
        "context_fingerprint": "a" * 64,
        "auth_key_id": "ad_1",
        "actor_role": "aptlyst_billing",
        "created_at": NOW_DT,
    }


@pytest.mark.asyncio
async def test_all_11_rpc_wrappers_and_scope_separation(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    org_id, acct_id, bp_id, actor_id, rev_id = (uuid.uuid4() for _ in range(5))
    tenant = _tenant(org_id)
    rt_q = [
        [_ledger_row(org_id, acct_id, bp_id, "reserve")],
        [_ledger_row(org_id, acct_id, bp_id, "consume")],
        [_ledger_row(org_id, acct_id, bp_id, "release")],
        [_ledger_row(org_id, acct_id, bp_id, "overrun")],
    ]
    ad_q = [
        [_acct_row(org_id, acct_id, bp_id)],
        [_ledger_row(org_id, acct_id, bp_id, "trial_grant")],
        [_ledger_row(org_id, acct_id, bp_id, "renewal_grant")],
        [_lifecycle_row(org_id, acct_id, bp_id)],
        [_ledger_row(org_id, acct_id, bp_id, "reversal")],
    ]
    rd_q = [
        [_ledger_row(org_id, acct_id, bp_id, "reserve")],
        [_lifecycle_row(org_id, acct_id, bp_id)],
    ]
    rt_s, ad_s, rd_s = [], [], []
    client = CreditLedgerRPCClient(
        signer=_signer(),
        runtime_session_factory=_factory(rt_q, rt_s),
        billing_session_factory=_factory(ad_q, ad_s),
        read_session_factory=_factory(rd_q, rd_s),
    )

    rt_common = dict(
        tenant=tenant, credit_account_id=acct_id, billing_period_id=bp_id,
        pool_type="managed_trial", amount_credits=10, idempotency_key="idem-1",
        generation_task_id=None, provider="groq", model_name="m1", conversion_version="v1",
    )
    assert (await client.reserve_credits(**rt_common)).entry_type == "reserve"
    assert (await client.consume_credits(**rt_common)).entry_type == "consume"
    assert (await client.release_credits(**rt_common)).entry_type == "release"
    assert (await client.record_overrun(**rt_common)).entry_type == "overrun"

    acct = await client.provision_credit_account(
        tenant=tenant, billing_period_id=bp_id, pool_type="managed_trial",
        idempotency_key="p-1", actor_user_id=actor_id,
    )
    assert acct.available_credits == 100
    assert (await client.grant_trial_credits(
        tenant=tenant, credit_account_id=acct_id, billing_period_id=bp_id,
        pool_type="managed_trial", amount_credits=10, idempotency_key="g1",
        reason="trial", actor_user_id=actor_id,
    )).entry_type == "trial_grant"
    assert (await client.grant_renewal_credits(
        tenant=tenant, credit_account_id=acct_id, billing_period_id=bp_id,
        pool_type="managed_trial", amount_credits=10, idempotency_key="g2",
        reason="renewal", actor_user_id=actor_id,
    )).entry_type == "renewal_grant"
    assert (await client.expire_credit_account(
        tenant=tenant, credit_account_id=acct_id, billing_period_id=bp_id,
        pool_type="managed_trial", idempotency_key="e1", actor_user_id=actor_id,
    )).event_type == "expired_to_closed"
    assert (await client.reverse_ledger_entry(
        tenant=tenant, credit_account_id=acct_id, billing_period_id=bp_id,
        pool_type="managed_trial", reverses_entry_id=rev_id, idempotency_key="rv1",
        reason="refund", actor_user_id=actor_id,
    )).entry_type == "reversal"

    assert len(await client.list_credit_ledger_entries(
        tenant=tenant, credit_account_id=acct_id, billing_period_id=bp_id,
        pool_type="managed_trial", limit=10, offset=0,
    )) == 1
    assert len(await client.list_credit_lifecycle_events(
        tenant=tenant, credit_account_id=acct_id, billing_period_id=bp_id,
        pool_type="managed_trial", limit=10, offset=0,
    )) == 1

    # Verify complete signed tokens NEVER appear in logs
    sent_token = rt_s[0].calls[0][1]["p_auth_token"]
    assert sent_token not in caplog.text
    assert "<redacted>" in caplog.text


@pytest.mark.asyncio
async def test_retry_backoff_exhaustion_and_invalid_responses() -> None:
    # Full jitter bounds: 25, 50, 100, 200, 400 cap
    assert compute_retry_delay_ms(1, rng_uniform=lambda a, b: b) == 25.0
    assert compute_retry_delay_ms(2, rng_uniform=lambda a, b: b) == 50.0
    assert compute_retry_delay_ms(5, rng_uniform=lambda a, b: b) == 400.0
    assert compute_retry_delay_ms(9, rng_uniform=lambda a, b: b) == 400.0

    org_id, acct_id, bp_id = (uuid.uuid4() for _ in range(3))
    tenant = _tenant(org_id)
    sleeps: list[float] = []

    async def _fake_sleep(secs: float) -> None:
        sleeps.append(secs)

    # Succeeds on 3rd attempt after 40001 and IDEMPOTENCY_SNAPSHOT_RETRY
    queue = [
        _dbapi_err("could not serialize access", sqlstate="40001"),
        _dbapi_err("IDEMPOTENCY_SNAPSHOT_RETRY: not visible", sqlstate="P0001"),
        [_ledger_row(org_id, acct_id, bp_id, "reserve")],
    ]
    sessions: list[_FakeSession] = []
    client = CreditLedgerRPCClient(
        signer=_signer(),
        runtime_session_factory=_factory(queue, sessions),
        sleep_fn=_fake_sleep,
        rng_uniform=lambda a, b: b,
    )
    res = await client.reserve_credits(
        tenant=tenant, credit_account_id=acct_id, billing_period_id=bp_id,
        pool_type="managed_trial", amount_credits=10, idempotency_key="r1",
        generation_task_id=None, provider="groq", model_name="m1", conversion_version="v1",
    )
    assert res.entry_type == "reserve"
    assert sleeps == [0.025, 0.05]
    assert len(sessions) == 3

    # Exhaustion raises TRANSIENT_DB_CONTENTION_EXHAUSTED after 4 attempts
    ex_queue = [_dbapi_err("deadlock detected", sqlstate="40P01") for _ in range(4)]
    client_ex = CreditLedgerRPCClient(
        signer=_signer(),
        runtime_session_factory=_factory(ex_queue, []),
        sleep_fn=_fake_sleep,
        rng_uniform=lambda a, b: b,
    )
    with pytest.raises(CreditLedgerTransientContentionError) as exc:
        await client_ex.reserve_credits(
            tenant=tenant, credit_account_id=acct_id, billing_period_id=bp_id,
            pool_type="managed_trial", amount_credits=10, idempotency_key="r2",
            generation_task_id=None, provider="groq", model_name="m1", conversion_version="v1",
        )
    assert exc.value.code == CreditLedgerErrorCode.TRANSIENT_DB_CONTENTION_EXHAUSTED
    assert exc.value.attempts == 4
    assert exc.value.request_id == "req-trace-42"

    # Malformed RPC response raises CreditLedgerResponseError
    bad_client = CreditLedgerRPCClient(
        signer=_signer(),
        runtime_session_factory=_factory([[{"broken": True}]], []),
    )
    with pytest.raises(CreditLedgerResponseError):
        await bad_client.reserve_credits(
            tenant=tenant, credit_account_id=acct_id, billing_period_id=bp_id,
            pool_type="managed_trial", amount_credits=10, idempotency_key="r3",
            generation_task_id=None, provider="groq", model_name="m1", conversion_version="v1",
        )


def test_pg_error_classification() -> None:
    assert isinstance(classify_pg_error(_dbapi_err("denied", sqlstate="42501")), CreditLedgerPermissionError)
    assert isinstance(classify_pg_error(_dbapi_err("dup", sqlstate="23505", constraint="uq_credit_ledger_org_idempotency_key")), CreditLedgerIdempotencyConflictError)
    assert isinstance(classify_pg_error(_dbapi_err("dup", sqlstate="23505", constraint="uq_credit_ledger_single_reversal")), CreditLedgerUniqueViolationError)
    assert isinstance(classify_pg_error(_dbapi_err("check failed", sqlstate="23514")), CreditLedgerInvariantError)
    assert isinstance(classify_pg_error(_dbapi_err("Billing auth token has expired", sqlstate="P0001")), CreditLedgerAuthError)
    assert isinstance(classify_pg_error(_dbapi_err("Credit account not found", sqlstate="P0001")), CreditLedgerNotFoundError)
    assert isinstance(classify_pg_error(_dbapi_err("Invalid pagination limit", sqlstate="P0001")), CreditLedgerValidationError)
    # Token text in PG error message must be redacted
    err = classify_pg_error(_dbapi_err("bad v1.k.payload.mac", sqlstate="P0001"))
    assert "payload.mac" not in str(err)
