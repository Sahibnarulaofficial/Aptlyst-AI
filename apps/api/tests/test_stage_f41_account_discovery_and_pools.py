"""Offline unit tests for Stage F.4.1 credit account discovery & role-pool config."""

from __future__ import annotations

import base64
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import os
import time
from typing import Any
import uuid

import pytest

from app.config import settings
from app.db.session import (
    get_credit_ledger_billing_session_factory,
    get_credit_ledger_runtime_session_factory,
)
from app.services.billing.credit_ledger.client import CreditLedgerRPCClient
from app.services.billing.credit_ledger.contract import (
    AUDIENCE_READ,
    AUDIENCE_RUNTIME,
    CreditAccountRecord,
    CreditLedgerAuthError,
    CreditLedgerKeyError,
    CreditLedgerPermissionError,
    CreditLedgerValidationError,
    READ_OPERATIONS,
    VerifiedTenantContext,
)
from app.services.billing.credit_ledger.signer import (
    CreditLedgerTokenSigner,
    HMACKeyEntry,
    HMACKeyring,
)


def _make_signer(clock_now: float | None = None) -> tuple[CreditLedgerTokenSigner, str, bytes]:
    now_s = clock_now if clock_now is not None else time.time()
    key_id = "rd_f41_k1"
    secret = os.urandom(32)
    other_secret = os.urandom(32)
    entry = HMACKeyEntry(
        key_id=key_id,
        audience=AUDIENCE_READ,
        secret_bytes=secret,
        status="active",
        not_before=datetime.fromtimestamp(now_s - 60, tz=timezone.utc),
    )
    rt_entry = HMACKeyEntry(
        key_id="rt_f41_k1",
        audience=AUDIENCE_RUNTIME,
        secret_bytes=other_secret,
        status="active",
        not_before=datetime.fromtimestamp(now_s - 60, tz=timezone.utc),
    )
    signer = CreditLedgerTokenSigner(
        HMACKeyring([entry, rt_entry]),
        clock_fn=(lambda: now_s),
    )
    return signer, key_id, secret


def _tenant(org_id: uuid.UUID | None = None) -> VerifiedTenantContext:
    return VerifiedTenantContext(
        organization_id=org_id or uuid.uuid4(),
        source="chatbot_owner_verified",
        request_id="req-f41",
    )


def _account_row(org_id: uuid.UUID, period_id: uuid.UUID, pool: str) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    return {
        "id": uuid.uuid4(),
        "organization_id": org_id,
        "billing_period_id": period_id,
        "pool_type": pool,
        "status": "active",
        "granted_credits": 1_000_000_000,
        "consumed_credits": 0,
        "reserved_credits": 0,
        "expired_credits": 0,
        "absorbed_overrun_credits": 0,
        "expired_at": None,
        "expiry_idempotency_key": None,
        "created_at": now,
        "updated_at": now,
    }


class _FakeResult:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def mappings(self) -> "_FakeResult":
        return self

    def all(self) -> list[dict[str, Any]]:
        return self._rows


class _FakeSession:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.committed = False

    async def execute(self, stmt: Any, params: dict[str, Any]) -> _FakeResult:
        self.calls.append((str(stmt), params))
        return _FakeResult(self._rows)

    async def commit(self) -> None:
        self.committed = True


def _session_factory(session: _FakeSession):
    @asynccontextmanager
    async def _ctx():
        yield session

    return _ctx


def test_read_operations_contains_list_accounts() -> None:
    assert "list_accounts" in READ_OPERATIONS


def test_sign_and_verify_account_discovery_token_11_claims() -> None:
    signer, _, _ = _make_signer()
    tenant = _tenant()
    period_id = uuid.uuid4()

    tok = signer.sign_account_discovery_token(
        tenant=tenant,
        billing_period_id=period_id,
        pool_type="included",
        limit=10,
        offset=0,
    )
    segs = tok.split(".")
    assert len(segs) == 4
    padded = segs[2] + "=" * ((4 - len(segs[2]) % 4) % 4)
    payload_parts = base64.urlsafe_b64decode(padded).decode("utf-8").split("|")
    assert len(payload_parts) == 11
    assert payload_parts[3] == "list_accounts"
    assert payload_parts[5] == "-"  # NULL credit_account_id

    signer.verify_account_discovery_claims(
        tok,
        organization_id=tenant.organization_id,
        billing_period_id=period_id,
        pool_type="included",
        limit=10,
        offset=0,
    )

    # Tenant mismatch
    with pytest.raises(CreditLedgerAuthError):
        signer.verify_account_discovery_claims(
            tok,
            organization_id=uuid.uuid4(),
            billing_period_id=period_id,
            pool_type="included",
            limit=10,
            offset=0,
        )

    # Invalid signature
    tampered = tok[:-2] + ("AA" if not tok.endswith("AA") else "BB")
    with pytest.raises(CreditLedgerAuthError):
        signer.verify_account_discovery_claims(
            tampered,
            organization_id=tenant.organization_id,
            billing_period_id=period_id,
            pool_type="included",
            limit=10,
            offset=0,
        )

    # Expired token (beyond -5s grace)
    now_s = time.time()
    exp_signer, _, _ = _make_signer(clock_now=now_s)
    old_tok = exp_signer.sign_account_discovery_token(
        tenant=tenant,
        billing_period_id=period_id,
        pool_type=None,
        limit=1,
        offset=0,
        ttl_seconds=-5,
    )
    later_signer, _, _ = _make_signer(clock_now=now_s + 10)
    with pytest.raises(CreditLedgerAuthError):
        later_signer.verify_account_discovery_claims(
            old_tok,
            organization_id=tenant.organization_id,
            billing_period_id=period_id,
            pool_type=None,
            limit=1,
            offset=0,
        )

    # Wrong operation
    rd_tok = signer.sign_read_token(
        tenant=tenant,
        operation="list_ledger",
        credit_account_id=uuid.uuid4(),
        billing_period_id=period_id,
        pool_type="included",
        limit=10,
        offset=0,
    )
    with pytest.raises(CreditLedgerAuthError):
        signer.verify_account_discovery_claims(
            rd_tok,
            organization_id=tenant.organization_id,
            billing_period_id=period_id,
            pool_type="included",
            limit=10,
            offset=0,
        )

    # Wrong audience
    rt_tok = signer.sign_runtime_token(
        tenant=tenant,
        operation="reserve",
        credit_account_id=uuid.uuid4(),
        billing_period_id=period_id,
        pool_type="included",
        amount_credits=100,
        idempotency_key="idem-1",
        generation_task_id=None,
        provider="gemini",
        model_name="gemini-3.5-flash-lite",
        conversion_version="v1",
    )
    with pytest.raises(CreditLedgerKeyError):
        signer.verify_account_discovery_claims(
            rt_tok,
            organization_id=tenant.organization_id,
            billing_period_id=period_id,
            pool_type="included",
            limit=10,
            offset=0,
        )


@pytest.mark.asyncio
async def test_client_list_credit_accounts_valid_pool_filter_and_bounds() -> None:
    signer, _, _ = _make_signer()
    tenant = _tenant()
    period_id = uuid.uuid4()
    session = _FakeSession(
        [
            _account_row(tenant.organization_id, period_id, "included"),
            _account_row(tenant.organization_id, period_id, "purchased"),
        ]
    )
    client = CreditLedgerRPCClient(signer=signer, read_session_factory=_session_factory(session))

    accounts = await client.list_credit_accounts(
        tenant=tenant,
        billing_period_id=period_id,
        pool_type=None,
        limit=100,
        offset=0,
    )
    assert len(accounts) == 2
    assert all(isinstance(a, CreditAccountRecord) for a in accounts)
    assert {a.pool_type for a in accounts} == {"included", "purchased"}
    assert session.committed is True
    assert "billing_ledger.list_credit_accounts" in session.calls[0][0]
    assert session.calls[0][1]["p_organization_id"] == tenant.organization_id

    # Pagination boundaries rejected
    for bad_limit, bad_offset in ((0, 0), (101, 0), (True, 0), (10, -1), (10, 10_001)):
        with pytest.raises(CreditLedgerValidationError):
            await client.list_credit_accounts(
                tenant=tenant,
                billing_period_id=period_id,
                limit=bad_limit,  # type: ignore[arg-type]
                offset=bad_offset,
            )

    # Invalid billing_period_id & blank pool_type rejected
    with pytest.raises(CreditLedgerValidationError):
        await client.list_credit_accounts(
            tenant=tenant,
            billing_period_id="not-a-uuid",  # type: ignore[arg-type]
        )
    with pytest.raises(CreditLedgerValidationError):
        await client.list_credit_accounts(
            tenant=tenant,
            billing_period_id=period_id,
            pool_type="   ",
        )


@pytest.mark.asyncio
async def test_client_missing_read_factory_fails_closed() -> None:
    signer, _, _ = _make_signer()
    client = CreditLedgerRPCClient(signer=signer)
    with pytest.raises(CreditLedgerPermissionError):
        await client.list_credit_accounts(
            tenant=_tenant(),
            billing_period_id=uuid.uuid4(),
        )


def test_role_pool_config_defaults_disabled_and_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    assert settings.credit_ledger_enabled is False
    assert settings.credit_ledger_runtime_database_url.get_secret_value() == ""
    assert settings.credit_ledger_billing_database_url.get_secret_value() == ""
    assert settings.credit_ledger_hmac_keyring_json.get_secret_value() == ""

    with pytest.raises(RuntimeError, match="disabled"):
        get_credit_ledger_runtime_session_factory()
    with pytest.raises(RuntimeError, match="disabled"):
        get_credit_ledger_billing_session_factory()

    monkeypatch.setattr(settings, "credit_ledger_enabled", True)
    with pytest.raises(RuntimeError, match="Missing dedicated database URL"):
        get_credit_ledger_runtime_session_factory()
    with pytest.raises(RuntimeError, match="Missing dedicated database URL"):
        get_credit_ledger_billing_session_factory()
