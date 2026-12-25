"""Unit tests for the Stage 3C.1.2C.3 Credit Ledger HMAC token signer and keyring."""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import json
import secrets
import uuid

import pytest

from app.services.billing.credit_ledger import (
    AUDIENCE_ADMIN,
    AUDIENCE_READ,
    AUDIENCE_RUNTIME,
    CreditLedgerAuthError,
    CreditLedgerKeyError,
    CreditLedgerTenantError,
    CreditLedgerTokenSigner,
    CreditLedgerValidationError,
    HMACKeyEntry,
    HMACKeyring,
    VerifiedTenantContext,
    b64url_decode_strict,
    b64url_decode_utf8_strict,
    b64url_encode_strict,
    redact_token,
    sha256_hex,
)

NOW_EPOCH = 1_800_000_000.0
NOW_DT = datetime.fromtimestamp(NOW_EPOCH, tz=timezone.utc)


def _make_keyring(*, extra: list[HMACKeyEntry] | None = None) -> tuple[HMACKeyring, dict[str, bytes]]:
    sec_rt = secrets.token_bytes(32)
    sec_ad = secrets.token_bytes(32)
    sec_rd = secrets.token_bytes(32)
    entries = [
        HMACKeyEntry("rt_v1", AUDIENCE_RUNTIME, sec_rt, "active", NOW_DT - timedelta(hours=1)),
        HMACKeyEntry("ad_v1", AUDIENCE_ADMIN, sec_ad, "active", NOW_DT - timedelta(hours=1)),
        HMACKeyEntry("rd_v1", AUDIENCE_READ, sec_rd, "active", NOW_DT - timedelta(hours=1)),
    ]
    if extra:
        entries.extend(extra)
    return HMACKeyring(entries), {"rt_v1": sec_rt, "ad_v1": sec_ad, "rd_v1": sec_rd}


def _tenant(org_id: uuid.UUID | None = None) -> VerifiedTenantContext:
    return VerifiedTenantContext(
        organization_id=org_id or uuid.uuid4(),
        source="membership_verified",
        request_id="req-c3-unit",
    )


def test_canonical_base64url_and_utf8_rejection() -> None:
    raw = b"\xfb\xff\xfehello"
    enc = b64url_encode_strict(raw)
    assert "=" not in enc and "+" not in enc and "/" not in enc
    assert b64url_decode_strict(enc) == raw
    assert b64url_decode_utf8_strict(b64url_encode_strict(b"managed_trial")) == "managed_trial"

    for bad in ("", "ab\ncd", "ab\r\ncd", "ab==", "ab=", " ab", "ab\t", "ab+c", "ab/c", "ab!c", "a"):
        with pytest.raises(CreditLedgerAuthError):
            b64url_decode_strict(bad)

    # Noncanonical trailing bits ('AB' vs 'AA' encode the same 1 byte 0x00)
    assert b64url_encode_strict(b"\x00") == "AA"
    with pytest.raises(CreditLedgerAuthError):
        b64url_decode_strict("AB")

    # NUL byte and invalid UTF-8
    with pytest.raises(CreditLedgerAuthError):
        b64url_decode_utf8_strict(b64url_encode_strict(b"abc\x00def"))
    with pytest.raises(CreditLedgerAuthError):
        b64url_decode_utf8_strict(b64url_encode_strict(b"\xff\xfe"))


def test_deterministic_runtime_admin_read_tokens_and_verification() -> None:
    kr, _ = _make_keyring()
    signer = CreditLedgerTokenSigner(kr, clock_fn=lambda: NOW_EPOCH)
    org_id, acct_id, bp_id, task_id, actor_id, rev_id = (uuid.uuid4() for _ in range(6))
    tenant = _tenant(org_id)

    rt_tok = signer.sign_runtime_token(
        tenant=tenant, operation="reserve", credit_account_id=acct_id,
        billing_period_id=bp_id, pool_type="managed_trial", amount_credits=25,
        idempotency_key="idem-1", generation_task_id=task_id,
        provider="groq", model_name="openai/gpt-oss-120b", conversion_version="v1",
    )
    rt_tok2 = signer.sign_runtime_token(
        tenant=tenant, operation="reserve", credit_account_id=acct_id,
        billing_period_id=bp_id, pool_type="managed_trial", amount_credits=25,
        idempotency_key="idem-1", generation_task_id=task_id,
        provider="groq", model_name="openai/gpt-oss-120b", conversion_version="v1",
    )
    assert rt_tok == rt_tok2
    assert signer.verify_runtime_claims(
        rt_tok, expected_operation="reserve", organization_id=org_id,
        credit_account_id=acct_id, billing_period_id=bp_id, pool_type="managed_trial",
        amount_credits=25, idempotency_key="idem-1", generation_task_id=task_id,
        provider="groq", model_name="openai/gpt-oss-120b", conversion_version="v1",
    ) == "rt_v1"

    # Exact wrong-arg / wrong-op / wrong-audience rejections
    with pytest.raises(CreditLedgerAuthError):
        signer.verify_runtime_claims(
            rt_tok, expected_operation="consume", organization_id=org_id,
            credit_account_id=acct_id, billing_period_id=bp_id, pool_type="managed_trial",
            amount_credits=25, idempotency_key="idem-1", generation_task_id=task_id,
            provider="groq", model_name="openai/gpt-oss-120b", conversion_version="v1",
        )
    with pytest.raises(CreditLedgerAuthError):
        signer.verify_runtime_claims(
            rt_tok, expected_operation="reserve", organization_id=uuid.uuid4(),
            credit_account_id=acct_id, billing_period_id=bp_id, pool_type="managed_trial",
            amount_credits=25, idempotency_key="idem-1", generation_task_id=task_id,
            provider="groq", model_name="openai/gpt-oss-120b", conversion_version="v1",
        )
    with pytest.raises(CreditLedgerKeyError):
        signer.verify_envelope(rt_tok, expected_audience=AUDIENCE_ADMIN, expected_operation="reserve")

    # Admin token (provision allows NULL account/amount/reverses/reason)
    prov_tok = signer.sign_admin_token(
        tenant=tenant, operation="provision", billing_period_id=bp_id,
        pool_type="managed_trial", idempotency_key="p-1", actor_user_id=actor_id,
    )
    assert signer.verify_admin_claims(
        prov_tok, expected_operation="provision", organization_id=org_id,
        credit_account_id=None, billing_period_id=bp_id, pool_type="managed_trial",
        amount_credits=None, idempotency_key="p-1", reverses_entry_id=None,
        reason=None, actor_user_id=actor_id,
    ) == "ad_v1"

    # Admin reversal token binds reason SHA-256 and reverses_entry_id
    rev_tok = signer.sign_admin_token(
        tenant=tenant, operation="reversal", credit_account_id=acct_id,
        billing_period_id=bp_id, pool_type="managed_trial", idempotency_key="rv-1",
        reverses_entry_id=rev_id, reason="billing correction", actor_user_id=actor_id,
    )
    assert signer.verify_admin_claims(
        rev_tok, expected_operation="reversal", organization_id=org_id,
        credit_account_id=acct_id, billing_period_id=bp_id, pool_type="managed_trial",
        amount_credits=None, idempotency_key="rv-1", reverses_entry_id=rev_id,
        reason="billing correction", actor_user_id=actor_id,
    ) == "ad_v1"
    with pytest.raises(CreditLedgerAuthError):
        signer.verify_admin_claims(
            rev_tok, expected_operation="reversal", organization_id=org_id,
            credit_account_id=acct_id, billing_period_id=bp_id, pool_type="managed_trial",
            amount_credits=None, idempotency_key="rv-1", reverses_entry_id=rev_id,
            reason="different reason", actor_user_id=actor_id,
        )
    assert sha256_hex("billing correction") in b64url_decode_utf8_strict(rev_tok.split(".")[2]).split("|")

    # Read token
    rd_tok = signer.sign_read_token(
        tenant=tenant, operation="list_ledger", credit_account_id=acct_id,
        billing_period_id=bp_id, pool_type="managed_trial", limit=100, offset=0,
    )
    assert signer.verify_read_claims(
        rd_tok, expected_operation="list_ledger", organization_id=org_id,
        credit_account_id=acct_id, billing_period_id=bp_id, pool_type="managed_trial",
        limit=100, offset=0,
    ) == "rd_v1"
    with pytest.raises(CreditLedgerValidationError):
        signer.sign_read_token(
            tenant=tenant, operation="list_ledger", credit_account_id=acct_id,
            billing_period_id=bp_id, pool_type="managed_trial", limit=1001, offset=0,
        )


def test_expiry_boundary_matrix() -> None:
    kr, _ = _make_keyring()
    t = [NOW_EPOCH]
    signer = CreditLedgerTokenSigner(kr, clock_fn=lambda: t[0])
    org_id, acct_id, bp_id = (uuid.uuid4() for _ in range(3))
    tenant = _tenant(org_id)

    tok_m5 = signer.sign_runtime_token(
        tenant=tenant, operation="reserve", credit_account_id=acct_id,
        billing_period_id=bp_id, pool_type="p", amount_credits=1,
        idempotency_key="i", generation_task_id=None,
        provider="groq", model_name="m", conversion_version="v1", ttl_seconds=-5,
    )
    tok_0 = signer.sign_runtime_token(
        tenant=tenant, operation="reserve", credit_account_id=acct_id,
        billing_period_id=bp_id, pool_type="p", amount_credits=1,
        idempotency_key="i", generation_task_id=None,
        provider="groq", model_name="m", conversion_version="v1", ttl_seconds=0,
    )
    tok_p65 = signer.sign_runtime_token(
        tenant=tenant, operation="reserve", credit_account_id=acct_id,
        billing_period_id=bp_id, pool_type="p", amount_credits=1,
        idempotency_key="i", generation_task_id=None,
        provider="groq", model_name="m", conversion_version="v1", ttl_seconds=65,
    )

    assert signer.verify_envelope(tok_m5, expected_audience=AUDIENCE_RUNTIME, expected_operation="reserve")[0] == "rt_v1"
    assert signer.verify_envelope(tok_0, expected_audience=AUDIENCE_RUNTIME, expected_operation="reserve")[0] == "rt_v1"
    assert signer.verify_envelope(tok_p65, expected_audience=AUDIENCE_RUNTIME, expected_operation="reserve")[0] == "rt_v1"

    # Fractional clock: advancing by 0.001s pushes tok_m5 past -5s boundary
    t[0] = NOW_EPOCH + 0.001
    with pytest.raises(CreditLedgerAuthError, match="expired"):
        signer.verify_envelope(tok_m5, expected_audience=AUDIENCE_RUNTIME, expected_operation="reserve")

    # Exceeding +65s at signing time is rejected
    with pytest.raises(CreditLedgerValidationError):
        signer.sign_runtime_token(
            tenant=tenant, operation="reserve", credit_account_id=acct_id,
            billing_period_id=bp_id, pool_type="p", amount_credits=1,
            idempotency_key="i", generation_task_id=None,
            provider="groq", model_name="m", conversion_version="v1", ttl_seconds=66,
        )
    # Rewinding clock by 1s pushes tok_p65 past +65s boundary at verify time
    t[0] = NOW_EPOCH - 1.0
    with pytest.raises(CreditLedgerAuthError, match="maximum allowed lifetime"):
        signer.verify_envelope(tok_p65, expected_audience=AUDIENCE_RUNTIME, expected_operation="reserve")


def test_key_rotation_revocation_independence_and_redaction() -> None:
    rot_sec = secrets.token_bytes(32)
    rev_sec = secrets.token_bytes(32)
    kr, secs = _make_keyring(
        extra=[
            HMACKeyEntry("rt_rot", AUDIENCE_RUNTIME, rot_sec, "rotating", NOW_DT - timedelta(hours=2), NOW_DT + timedelta(hours=1)),
            HMACKeyEntry("rt_rev", AUDIENCE_RUNTIME, rev_sec, "revoked", NOW_DT - timedelta(hours=2), revoked_at=NOW_DT - timedelta(minutes=1)),
        ]
    )
    # Shared secret across audiences is forbidden
    with pytest.raises(CreditLedgerKeyError, match="independent"):
        HMACKeyring([
            HMACKeyEntry("k1", AUDIENCE_RUNTIME, secs["rt_v1"], "active", NOW_DT - timedelta(hours=1)),
            HMACKeyEntry("k2", AUDIENCE_ADMIN, secs["rt_v1"], "active", NOW_DT - timedelta(hours=1)),
        ])

    # Rotating key cannot sign, but verifies valid tokens
    with pytest.raises(CreditLedgerKeyError):
        kr.get_signing_key(AUDIENCE_RUNTIME, now=NOW_DT, key_id="rt_rot")
    assert kr.get_verification_key("rt_rot", AUDIENCE_RUNTIME, now=NOW_DT).key_id == "rt_rot"

    # Revoked key cannot sign or verify
    with pytest.raises(CreditLedgerKeyError):
        kr.get_verification_key("rt_rev", AUDIENCE_RUNTIME, now=NOW_DT)

    # Raw secret bytes never appear in repr()
    assert repr(kr).find("rt_v1") >= 0
    for entry in (
        HMACKeyEntry("k_rep", AUDIENCE_RUNTIME, secs["rt_v1"], "active", NOW_DT),
    ):
        assert secs["rt_v1"].hex() not in repr(entry)
        assert "redacted" in repr(entry)

    # Raw UUID instead of VerifiedTenantContext is rejected
    signer = CreditLedgerTokenSigner(kr, clock_fn=lambda: NOW_EPOCH)
    with pytest.raises(CreditLedgerTenantError):
        signer.sign_runtime_token(
            tenant=uuid.uuid4(),  # type: ignore[arg-type]
            operation="reserve", credit_account_id=uuid.uuid4(),
            billing_period_id=uuid.uuid4(), pool_type="p", amount_credits=1,
            idempotency_key="i", generation_task_id=None,
            provider="groq", model_name="m", conversion_version="v1",
        )

    # redact_token hides payload and signature
    tok = signer.sign_runtime_token(
        tenant=_tenant(), operation="reserve", credit_account_id=uuid.uuid4(),
        billing_period_id=uuid.uuid4(), pool_type="p", amount_credits=1,
        idempotency_key="secret-idem", generation_task_id=None,
        provider="groq", model_name="m", conversion_version="v1",
    )
    stub = redact_token(tok)
    assert stub == "v1.rt_v1.<redacted>.<redacted>"
    assert tok.split(".")[2] not in stub and tok.split(".")[3] not in stub

    # Missing config fails closed (including production)
    with pytest.raises(CreditLedgerKeyError, match="production"):
        HMACKeyring.from_json_config("", deployment_env="production")

    # Valid JSON config round-trip
    cfg_json = json.dumps([
        {
            "key_id": "rt_cfg",
            "audience": AUDIENCE_RUNTIME,
            "secret_b64": base64.b64encode(secrets.token_bytes(32)).decode("ascii"),
            "status": "active",
            "not_before": (NOW_DT - timedelta(minutes=5)).isoformat(),
        }
    ])
    parsed = HMACKeyring.from_json_config(cfg_json, deployment_env="test")
    assert parsed.get_signing_key(AUDIENCE_RUNTIME, now=NOW_DT).key_id == "rt_cfg"
