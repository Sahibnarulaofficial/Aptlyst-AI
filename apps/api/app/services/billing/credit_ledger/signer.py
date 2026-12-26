"""HMAC-SHA256 token signer and strict verifier for Credit Ledger SQL RPCs.

Reproduces the exact token format, canonical Base64URL encoding, UUID/integer
formatting, audience isolation, key lifecycle checks, and `-5s / +65s` expiry
window implemented in Alembic migration `f9a0b1c2d3e8`.

Security guarantees:
- Independent secrets required per audience (`runtime`, `admin`, `read`).
- Never silently falls back to a development or default secret in production.
- Never exposes secret bytes or complete signed tokens in logs, errors, or repr().
- Uses `hmac.compare_digest` for constant-time MAC verification.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import re
import time
from typing import Callable
import uuid

from pydantic import SecretStr

from app.config import is_production_environment
from app.services.billing.credit_ledger.contract import (
    ADMIN_OPERATIONS,
    ALL_AUDIENCES,
    AUDIENCE_ADMIN,
    AUDIENCE_READ,
    AUDIENCE_RUNTIME,
    AUDIENCE_SEGMENT_COUNTS,
    ALLOWED_KEY_STATUSES,
    CANONICAL_NONNEG_INT_PATTERN,
    CANONICAL_POS_INT_PATTERN,
    CANONICAL_SHA256_HEX_PATTERN,
    CANONICAL_UUID_PATTERN,
    CreditLedgerAuthError,
    CreditLedgerKeyError,
    CreditLedgerTenantError,
    CreditLedgerValidationError,
    EXPIRY_FUTURE_MAX_SECONDS,
    EXPIRY_PAST_GRACE_SECONDS,
    HMAC_SHA256_DIGEST_BYTES,
    KEY_ID_PATTERN,
    MAX_DISCOVERY_LIMIT,
    MAX_DISCOVERY_OFFSET,
    MAX_PAGE_LIMIT,
    MAX_PAGE_OFFSET,
    MIN_DISCOVERY_LIMIT,
    MIN_DISCOVERY_OFFSET,
    MIN_PAGE_LIMIT,
    MIN_PAGE_OFFSET,
    MIN_SECRET_BYTES,
    READ_OPERATIONS,
    RUNTIME_OPERATIONS,
    TOKEN_VERSION,
    VerifiedTenantContext,
)

_B64URL_ALPHA_PATTERN = re.compile(r"\A[A-Za-z0-9_-]+\Z")


def redact_token(token: str | None) -> str:
    """Return a non-sensitive diagnostic stub without payload or signature bytes."""
    if not token or not isinstance(token, str):
        return "<missing>"
    segs = token.split(".")
    if len(segs) >= 2 and KEY_ID_PATTERN.match(segs[1]):
        return f"{segs[0]}.{segs[1]}.<redacted>.<redacted>"
    return "<redacted>"


def b64url_encode_strict(raw: bytes) -> str:
    """Encode bytes as canonical unpadded RFC 4648 Base64URL."""
    if not isinstance(raw, (bytes, bytearray)):
        raise CreditLedgerValidationError("Base64URL input must be bytes.")
    return base64.urlsafe_b64encode(bytes(raw)).rstrip(b"=").decode("ascii")


def b64url_decode_strict(segment: str) -> bytes:
    """Decode canonical unpadded RFC 4648 Base64URL; reject whitespace, padding, and noncanonical bits."""
    if not isinstance(segment, str) or not segment:
        raise CreditLedgerAuthError("Invalid base64url token segment: empty.")
    if "\r" in segment or "\n" in segment:
        raise CreditLedgerAuthError("Invalid base64url token segment: contains newline.")
    if not _B64URL_ALPHA_PATTERN.match(segment):
        raise CreditLedgerAuthError("Invalid base64url token segment: illegal character.")
    if len(segment) % 4 == 1:
        raise CreditLedgerAuthError("Invalid base64url token segment: illegal length.")
    padded = segment + ("=" * ((4 - len(segment) % 4) % 4))
    try:
        decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as exc:
        raise CreditLedgerAuthError("Invalid base64url token segment: decode failed.") from exc
    if b64url_encode_strict(decoded) != segment:
        raise CreditLedgerAuthError("Invalid base64url token segment: non-canonical encoding.")
    return decoded


def b64url_decode_utf8_strict(segment: str) -> str:
    """Decode canonical Base64URL bytes strictly as UTF-8 with zero NUL bytes."""
    raw = b64url_decode_strict(segment)
    if b"\x00" in raw:
        raise CreditLedgerAuthError("Invalid token segment: contains NUL byte.")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CreditLedgerAuthError("Invalid token segment: invalid UTF-8.") from exc


def sha256_hex(value: str) -> str:
    """Return lowercase hex SHA-256 of exact UTF-8 string."""
    if not isinstance(value, str):
        raise CreditLedgerValidationError("SHA-256 input must be a string.")
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _format_uuid_claim(value: uuid.UUID | None, *, nullable: bool, field_name: str) -> str:
    if value is None:
        if not nullable:
            raise CreditLedgerValidationError(f"{field_name} is required.")
        return "-"
    if not isinstance(value, uuid.UUID):
        raise CreditLedgerValidationError(f"{field_name} must be a UUID.")
    return str(value).lower()


def _format_text_claim(
    value: str | None,
    *,
    nullable: bool,
    field_name: str,
    max_len: int | None = None,
    require_non_blank: bool = True,
) -> str:
    if value is None:
        if not nullable:
            raise CreditLedgerValidationError(f"{field_name} is required.")
        return "-"
    if not isinstance(value, str):
        raise CreditLedgerValidationError(f"{field_name} must be a string.")
    if "\x00" in value:
        raise CreditLedgerValidationError(f"{field_name} must not contain NUL bytes.")
    if require_non_blank and not value.strip():
        raise CreditLedgerValidationError(f"{field_name} must not be blank.")
    if max_len is not None and len(value) > max_len:
        raise CreditLedgerValidationError(f"{field_name} exceeds max length {max_len}.")
    return b64url_encode_strict(value.encode("utf-8"))


def _format_int_claim(
    value: int | None,
    *,
    nullable: bool,
    field_name: str,
    minimum: int = 0,
    maximum: int | None = None,
) -> str:
    if value is None:
        if not nullable:
            raise CreditLedgerValidationError(f"{field_name} is required.")
        return "-"
    if isinstance(value, bool) or not isinstance(value, int):
        raise CreditLedgerValidationError(f"{field_name} must be an integer.")
    if value < minimum:
        raise CreditLedgerValidationError(f"{field_name} must be >= {minimum}.")
    if maximum is not None and value > maximum:
        raise CreditLedgerValidationError(f"{field_name} must be <= {maximum}.")
    return str(value)


def _assert_tenant_context(tenant: VerifiedTenantContext | None) -> VerifiedTenantContext:
    if not isinstance(tenant, VerifiedTenantContext):
        raise CreditLedgerTenantError(
            "VerifiedTenantContext is required; raw organization UUIDs are not accepted."
        )
    if not isinstance(tenant.organization_id, uuid.UUID):
        raise CreditLedgerTenantError("VerifiedTenantContext.organization_id must be a UUID.")
    return tenant


def _assert_uuid_claim_eq(claim: str, expected: uuid.UUID | None, *, nullable: bool, field_name: str) -> None:
    if expected is None:
        if not nullable or claim != "-":
            raise CreditLedgerAuthError(f"Auth claim mismatch for {field_name}.")
        return
    if not CANONICAL_UUID_PATTERN.match(claim) or uuid.UUID(claim) != expected:
        raise CreditLedgerAuthError(f"Auth claim mismatch for {field_name}.")


def _assert_text_claim_eq(claim: str, expected: str | None, *, nullable: bool, field_name: str) -> None:
    if expected is None:
        if not nullable or claim != "-":
            raise CreditLedgerAuthError(f"Auth claim mismatch for {field_name}.")
        return
    decoded = b64url_decode_utf8_strict(claim)
    if decoded != expected:
        raise CreditLedgerAuthError(f"Auth claim mismatch for {field_name}.")


def _assert_int_claim_eq(claim: str, expected: int | None, *, nullable: bool, field_name: str) -> None:
    if expected is None:
        if not nullable or claim != "-":
            raise CreditLedgerAuthError(f"Auth claim mismatch for {field_name}.")
        return
    if not CANONICAL_NONNEG_INT_PATTERN.match(claim) or int(claim) != expected:
        raise CreditLedgerAuthError(f"Auth claim mismatch for {field_name}.")


@dataclass(frozen=True)
class HMACKeyEntry:
    """In-memory representation of a row in `billing_ledger.hmac_keys`."""

    key_id: str
    audience: str
    secret_bytes: bytes
    status: str
    not_before: datetime
    expires_at: datetime | None = None
    revoked_at: datetime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.key_id, str) or not KEY_ID_PATTERN.match(self.key_id):
            raise CreditLedgerKeyError("Invalid HMAC key_id format.")
        if self.audience not in ALL_AUDIENCES:
            raise CreditLedgerKeyError(f"Unsupported HMAC audience '{self.audience}'.")
        if not isinstance(self.secret_bytes, bytes) or len(self.secret_bytes) < MIN_SECRET_BYTES:
            raise CreditLedgerKeyError(
                f"HMAC secret for key '{self.key_id}' must be at least {MIN_SECRET_BYTES} bytes."
            )
        if self.status not in ALLOWED_KEY_STATUSES:
            raise CreditLedgerKeyError(f"Invalid HMAC key status '{self.status}'.")
        if self.not_before.tzinfo is None:
            raise CreditLedgerKeyError("not_before must be timezone-aware.")
        if self.expires_at is not None:
            if self.expires_at.tzinfo is None:
                raise CreditLedgerKeyError("expires_at must be timezone-aware.")
            if self.expires_at <= self.not_before:
                raise CreditLedgerKeyError("expires_at must be after not_before.")
        if self.status == "revoked" and self.revoked_at is None:
            raise CreditLedgerKeyError("Revoked HMAC keys require revoked_at.")
        if self.status != "revoked" and self.revoked_at is not None:
            raise CreditLedgerKeyError("Non-revoked HMAC keys must not set revoked_at.")

    def __repr__(self) -> str:
        return (
            f"HMACKeyEntry(key_id={self.key_id!r}, audience={self.audience!r}, "
            f"status={self.status!r}, secret_bytes=<redacted:{len(self.secret_bytes)}B>)"
        )

    def is_valid_at(self, now: datetime, *, allow_rotating: bool) -> bool:
        allowed = ("active", "rotating") if allow_rotating else ("active",)
        if self.status not in allowed or self.revoked_at is not None:
            return False
        if now < self.not_before:
            return False
        if self.expires_at is not None and now >= self.expires_at:
            return False
        return True


class HMACKeyring:
    """Audience-isolated HMAC keyring matching `billing_ledger.hmac_keys` semantics."""

    def __init__(self, entries: list[HMACKeyEntry]) -> None:
        if not entries:
            raise CreditLedgerKeyError("HMAC keyring must contain at least one key.")
        by_id: dict[str, HMACKeyEntry] = {}
        seen_secrets: dict[bytes, str] = {}
        for entry in entries:
            if entry.key_id in by_id:
                raise CreditLedgerKeyError(f"Duplicate HMAC key_id '{entry.key_id}'.")
            # Enforce independent secrets across audiences.
            prev_aud = seen_secrets.get(entry.secret_bytes)
            if prev_aud is not None and prev_aud != entry.audience:
                raise CreditLedgerKeyError(
                    "HMAC secrets must be independent across token audiences."
                )
            seen_secrets[entry.secret_bytes] = entry.audience
            by_id[entry.key_id] = entry
        self._by_id = by_id

    def __repr__(self) -> str:
        return f"HMACKeyring(key_ids={sorted(self._by_id.keys())!r})"

    def get_signing_key(self, audience: str, *, now: datetime, key_id: str | None = None) -> HMACKeyEntry:
        if audience not in ALL_AUDIENCES:
            raise CreditLedgerKeyError(f"Unsupported HMAC audience '{audience}'.")
        if key_id is not None:
            entry = self._by_id.get(key_id)
            if entry is None or entry.audience != audience or not entry.is_valid_at(now, allow_rotating=False):
                raise CreditLedgerKeyError(
                    f"Requested signing key '{key_id}' is unavailable, revoked, expired, or wrong audience."
                )
            return entry

        candidates = [
            e for e in self._by_id.values()
            if e.audience == audience and e.is_valid_at(now, allow_rotating=False)
        ]
        if not candidates:
            raise CreditLedgerKeyError(f"No active signing key configured for audience '{audience}'.")
        # Deterministic selection: newest not_before, then lexicographic key_id.
        candidates.sort(key=lambda e: (e.not_before, e.key_id), reverse=True)
        return candidates[0]

    def get_verification_key(self, key_id: str, audience: str, *, now: datetime) -> HMACKeyEntry:
        entry = self._by_id.get(key_id)
        if entry is None or entry.audience != audience or not entry.is_valid_at(now, allow_rotating=True):
            raise CreditLedgerKeyError(
                "Billing auth key unavailable, revoked, or wrong audience."
            )
        return entry

    @classmethod
    def from_json_config(
        cls,
        raw_json: str | SecretStr | None,
        *,
        deployment_env: str | None = None,
    ) -> "HMACKeyring":
        """Parse keyring JSON from secrets/config; fail closed on missing or invalid data."""
        raw = raw_json.get_secret_value() if isinstance(raw_json, SecretStr) else raw_json
        if not isinstance(raw, str) or not raw.strip():
            env_label = "production" if is_production_environment(deployment_env) else "configured"
            raise CreditLedgerKeyError(
                f"Credit ledger HMAC keyring is missing for {env_label} environment."
            )
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise CreditLedgerKeyError("Credit ledger HMAC keyring is not valid JSON.") from exc
        if not isinstance(payload, list) or not payload:
            raise CreditLedgerKeyError("Credit ledger HMAC keyring JSON must be a non-empty list.")

        entries: list[HMACKeyEntry] = []
        for idx, item in enumerate(payload):
            if not isinstance(item, dict):
                raise CreditLedgerKeyError(f"HMAC keyring entry {idx} must be an object.")
            try:
                secret_bytes = base64.b64decode(item["secret_b64"], validate=True)
                not_before = datetime.fromisoformat(item["not_before"])
                expires_at = datetime.fromisoformat(item["expires_at"]) if item.get("expires_at") else None
                revoked_at = datetime.fromisoformat(item["revoked_at"]) if item.get("revoked_at") else None
                entries.append(
                    HMACKeyEntry(
                        key_id=item["key_id"],
                        audience=item["audience"],
                        secret_bytes=secret_bytes,
                        status=item["status"],
                        not_before=not_before,
                        expires_at=expires_at,
                        revoked_at=revoked_at,
                    )
                )
            except CreditLedgerKeyError:
                raise
            except (KeyError, TypeError, ValueError) as exc:
                raise CreditLedgerKeyError(
                    f"HMAC keyring entry {idx} is malformed."
                ) from exc
        return cls(entries)


class CreditLedgerTokenSigner:
    """Signs and strictly verifies v1 HMAC-SHA256 tokens matching SQL migration `f9a0b1c2d3e8`."""

    def __init__(
        self,
        keyring: HMACKeyring,
        *,
        default_ttl_seconds: int = 30,
        clock_fn: Callable[[], float] | None = None,
    ) -> None:
        if isinstance(default_ttl_seconds, bool) or not (1 <= default_ttl_seconds <= EXPIRY_FUTURE_MAX_SECONDS):
            raise CreditLedgerValidationError(
                f"default_ttl_seconds must be within 1..{EXPIRY_FUTURE_MAX_SECONDS}."
            )
        self._keyring = keyring
        self._default_ttl_seconds = default_ttl_seconds
        self._clock_fn = clock_fn or time.time

    def __repr__(self) -> str:
        return (
            f"CreditLedgerTokenSigner(keyring={self._keyring!r}, "
            f"default_ttl_seconds={self._default_ttl_seconds})"
        )

    def _now_and_exp(self, ttl_seconds: int | None) -> tuple[datetime, int]:
        now_epoch = self._clock_fn()
        now_dt = datetime.fromtimestamp(now_epoch, tz=timezone.utc)
        ttl = self._default_ttl_seconds if ttl_seconds is None else ttl_seconds
        if isinstance(ttl, bool) or not isinstance(ttl, int) or ttl < -EXPIRY_PAST_GRACE_SECONDS or ttl > EXPIRY_FUTURE_MAX_SECONDS:
            raise CreditLedgerValidationError(
                f"Token ttl_seconds must be within -{EXPIRY_PAST_GRACE_SECONDS}..{EXPIRY_FUTURE_MAX_SECONDS}."
            )
        exp_epoch = int(now_epoch) + ttl
        return now_dt, exp_epoch

    def _sign_parts(self, key: HMACKeyEntry, parts: list[str]) -> str:
        expected_count = AUDIENCE_SEGMENT_COUNTS[key.audience]
        if len(parts) != expected_count:
            raise CreditLedgerValidationError(
                f"Expected {expected_count} payload segments for {key.audience}, got {len(parts)}."
            )
        payload_bytes = "|".join(parts).encode("utf-8")
        if b"\x00" in payload_bytes:
            raise CreditLedgerValidationError("Token payload must not contain NUL bytes.")
        mac_bytes = hmac.new(key.secret_bytes, payload_bytes, hashlib.sha256).digest()
        return f"{TOKEN_VERSION}.{key.key_id}.{b64url_encode_strict(payload_bytes)}.{b64url_encode_strict(mac_bytes)}"

    def sign_runtime_token(
        self,
        *,
        tenant: VerifiedTenantContext,
        operation: str,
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
        key_id: str | None = None,
    ) -> str:
        verified = _assert_tenant_context(tenant)
        if operation not in RUNTIME_OPERATIONS:
            raise CreditLedgerValidationError(f"Unsupported runtime operation '{operation}'.")
        now_dt, exp_epoch = self._now_and_exp(ttl_seconds)
        key = self._keyring.get_signing_key(AUDIENCE_RUNTIME, now=now_dt, key_id=key_id)
        parts = [
            TOKEN_VERSION,
            key.key_id,
            AUDIENCE_RUNTIME,
            operation,
            _format_uuid_claim(verified.organization_id, nullable=False, field_name="organization_id"),
            _format_uuid_claim(credit_account_id, nullable=False, field_name="credit_account_id"),
            _format_uuid_claim(billing_period_id, nullable=False, field_name="billing_period_id"),
            _format_text_claim(pool_type, nullable=False, field_name="pool_type", max_len=32),
            _format_int_claim(amount_credits, nullable=False, field_name="amount_credits", minimum=1),
            _format_text_claim(idempotency_key, nullable=False, field_name="idempotency_key", max_len=128),
            str(exp_epoch),
            _format_uuid_claim(generation_task_id, nullable=True, field_name="generation_task_id"),
            _format_text_claim(provider, nullable=False, field_name="provider", max_len=32),
            _format_text_claim(model_name, nullable=False, field_name="model_name", max_len=128),
            _format_text_claim(conversion_version, nullable=False, field_name="conversion_version", max_len=32),
        ]
        return self._sign_parts(key, parts)

    def sign_admin_token(
        self,
        *,
        tenant: VerifiedTenantContext,
        operation: str,
        billing_period_id: uuid.UUID,
        pool_type: str,
        idempotency_key: str,
        actor_user_id: uuid.UUID,
        credit_account_id: uuid.UUID | None = None,
        amount_credits: int | None = None,
        reverses_entry_id: uuid.UUID | None = None,
        reason: str | None = None,
        ttl_seconds: int | None = None,
        key_id: str | None = None,
    ) -> str:
        verified = _assert_tenant_context(tenant)
        if operation not in ADMIN_OPERATIONS:
            raise CreditLedgerValidationError(f"Unsupported admin operation '{operation}'.")
        acct_nullable = operation == "provision"
        amt_nullable = operation in ("provision", "expiry", "reversal")
        rev_nullable = operation != "reversal"
        reason_nullable = operation in ("provision", "expiry")

        if reason is None:
            if not reason_nullable:
                raise CreditLedgerValidationError(f"reason is required for '{operation}'.")
            reason_claim = "-"
        else:
            if not isinstance(reason, str) or not reason.strip():
                raise CreditLedgerValidationError(f"reason must be non-blank for '{operation}'.")
            reason_claim = sha256_hex(reason)

        now_dt, exp_epoch = self._now_and_exp(ttl_seconds)
        key = self._keyring.get_signing_key(AUDIENCE_ADMIN, now=now_dt, key_id=key_id)
        parts = [
            TOKEN_VERSION,
            key.key_id,
            AUDIENCE_ADMIN,
            operation,
            _format_uuid_claim(verified.organization_id, nullable=False, field_name="organization_id"),
            _format_uuid_claim(credit_account_id, nullable=acct_nullable, field_name="credit_account_id"),
            _format_uuid_claim(billing_period_id, nullable=False, field_name="billing_period_id"),
            _format_text_claim(pool_type, nullable=False, field_name="pool_type", max_len=32),
            _format_int_claim(amount_credits, nullable=amt_nullable, field_name="amount_credits", minimum=1),
            _format_text_claim(idempotency_key, nullable=False, field_name="idempotency_key", max_len=128),
            str(exp_epoch),
            _format_uuid_claim(reverses_entry_id, nullable=rev_nullable, field_name="reverses_entry_id"),
            reason_claim,
            _format_uuid_claim(actor_user_id, nullable=False, field_name="actor_user_id"),
        ]
        return self._sign_parts(key, parts)

    def sign_read_token(
        self,
        *,
        tenant: VerifiedTenantContext,
        operation: str,
        credit_account_id: uuid.UUID,
        billing_period_id: uuid.UUID,
        pool_type: str,
        limit: int,
        offset: int,
        ttl_seconds: int | None = None,
        key_id: str | None = None,
    ) -> str:
        verified = _assert_tenant_context(tenant)
        if operation not in READ_OPERATIONS:
            raise CreditLedgerValidationError(f"Unsupported read operation '{operation}'.")
        now_dt, exp_epoch = self._now_and_exp(ttl_seconds)
        key = self._keyring.get_signing_key(AUDIENCE_READ, now=now_dt, key_id=key_id)
        parts = [
            TOKEN_VERSION,
            key.key_id,
            AUDIENCE_READ,
            operation,
            _format_uuid_claim(verified.organization_id, nullable=False, field_name="organization_id"),
            _format_uuid_claim(credit_account_id, nullable=False, field_name="credit_account_id"),
            _format_uuid_claim(billing_period_id, nullable=False, field_name="billing_period_id"),
            _format_text_claim(pool_type, nullable=False, field_name="pool_type", max_len=32),
            _format_int_claim(limit, nullable=False, field_name="limit", minimum=MIN_PAGE_LIMIT, maximum=MAX_PAGE_LIMIT),
            _format_int_claim(offset, nullable=False, field_name="offset", minimum=MIN_PAGE_OFFSET, maximum=MAX_PAGE_OFFSET),
            str(exp_epoch),
        ]
        return self._sign_parts(key, parts)

    def sign_account_discovery_token(
        self,
        *,
        tenant: VerifiedTenantContext,
        billing_period_id: uuid.UUID,
        pool_type: str | None = None,
        limit: int = 20,
        offset: int = 0,
        ttl_seconds: int | None = None,
        key_id: str | None = None,
    ) -> str:
        """Sign the 11-claim read token for `billing_ledger.list_credit_accounts`.

        Matches migration `a0b1c2d3e4f9`:
        `[5]=organization_id, [6]=NULL('-'), [7]=billing_period_id,
         [8]=pool_type (nullable), [9]=limit (1..100), [10]=offset (0..10000), [11]=exp_epoch`.
        """
        verified = _assert_tenant_context(tenant)
        now_dt, exp_epoch = self._now_and_exp(ttl_seconds)
        key = self._keyring.get_signing_key(AUDIENCE_READ, now=now_dt, key_id=key_id)
        parts = [
            TOKEN_VERSION,
            key.key_id,
            AUDIENCE_READ,
            "list_accounts",
            _format_uuid_claim(verified.organization_id, nullable=False, field_name="organization_id"),
            "-",
            _format_uuid_claim(billing_period_id, nullable=False, field_name="billing_period_id"),
            _format_text_claim(pool_type, nullable=True, field_name="pool_type", max_len=32),
            _format_int_claim(limit, nullable=False, field_name="limit", minimum=MIN_DISCOVERY_LIMIT, maximum=MAX_DISCOVERY_LIMIT),
            _format_int_claim(offset, nullable=False, field_name="offset", minimum=MIN_DISCOVERY_OFFSET, maximum=MAX_DISCOVERY_OFFSET),
            str(exp_epoch),
        ]
        return self._sign_parts(key, parts)

    def verify_account_discovery_claims(
        self,
        token: str,
        *,
        organization_id: uuid.UUID,
        billing_period_id: uuid.UUID,
        pool_type: str | None,
        limit: int,
        offset: int,
    ) -> str:
        """Verify an 11-claim `list_accounts` read token against expected discovery parameters."""
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or limit < MIN_DISCOVERY_LIMIT
            or limit > MAX_DISCOVERY_LIMIT
        ):
            raise CreditLedgerValidationError(
                f"limit must be within {MIN_DISCOVERY_LIMIT}..{MAX_DISCOVERY_LIMIT}."
            )
        if (
            isinstance(offset, bool)
            or not isinstance(offset, int)
            or offset < MIN_DISCOVERY_OFFSET
            or offset > MAX_DISCOVERY_OFFSET
        ):
            raise CreditLedgerValidationError(
                f"offset must be within {MIN_DISCOVERY_OFFSET}..{MAX_DISCOVERY_OFFSET}."
            )

        key_id, p = self.verify_envelope(
            token, expected_audience=AUDIENCE_READ, expected_operation="list_accounts"
        )
        _assert_uuid_claim_eq(p[4], organization_id, nullable=False, field_name="organization_id")
        if p[5] != "-":
            raise CreditLedgerAuthError("Auth claim mismatch for credit_account_id.")
        _assert_uuid_claim_eq(p[6], billing_period_id, nullable=False, field_name="billing_period_id")
        _assert_text_claim_eq(p[7], pool_type, nullable=True, field_name="pool_type")
        _assert_int_claim_eq(p[8], limit, nullable=False, field_name="limit")
        _assert_int_claim_eq(p[9], offset, nullable=False, field_name="offset")
        return key_id

    def verify_envelope(
        self,
        token: str,
        *,
        expected_audience: str,
        expected_operation: str,
    ) -> tuple[str, list[str]]:
        """Verify token envelope, key status, HMAC-SHA256 MAC, and `-5s / +65s` expiry window."""
        if not isinstance(token, str) or not token:
            raise CreditLedgerAuthError("Billing auth token is required.")
        if any(ch.isspace() for ch in token):
            raise CreditLedgerAuthError("Billing auth token contains unexpected whitespace.")
        segments = token.split(".")
        if len(segments) != 4:
            raise CreditLedgerAuthError("Billing auth token envelope must have exactly 4 segments.")
        if segments[0] != TOKEN_VERSION:
            raise CreditLedgerAuthError("Unsupported billing auth token version.")
        key_id = segments[1]
        if not KEY_ID_PATTERN.match(key_id):
            raise CreditLedgerAuthError("Invalid billing auth key_id format.")

        payload_bytes = b64url_decode_strict(segments[2])
        if b"\x00" in payload_bytes:
            raise CreditLedgerAuthError("Billing auth token payload contains NUL byte.")
        try:
            payload_text = payload_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise CreditLedgerAuthError("Billing auth token payload is not valid UTF-8.") from exc

        mac_bytes = b64url_decode_strict(segments[3])
        if len(mac_bytes) != HMAC_SHA256_DIGEST_BYTES:
            raise CreditLedgerAuthError("Invalid billing auth token signature length.")

        now_epoch = self._clock_fn()
        now_dt = datetime.fromtimestamp(now_epoch, tz=timezone.utc)
        key = self._keyring.get_verification_key(key_id, expected_audience, now=now_dt)

        expected_mac = hmac.new(key.secret_bytes, payload_bytes, hashlib.sha256).digest()
        if not hmac.compare_digest(mac_bytes, expected_mac):
            raise CreditLedgerAuthError("Invalid billing auth token signature.")

        parts = payload_text.split("|")
        expected_count = AUDIENCE_SEGMENT_COUNTS.get(expected_audience)
        if expected_count is None or len(parts) != expected_count:
            raise CreditLedgerAuthError("Invalid billing auth token claim count.")
        if (
            parts[0] != TOKEN_VERSION
            or parts[1] != key_id
            or parts[2] != expected_audience
            or parts[3] != expected_operation
        ):
            raise CreditLedgerAuthError("Billing auth token header/audience/operation mismatch.")

        if not CANONICAL_POS_INT_PATTERN.match(parts[10]):
            raise CreditLedgerAuthError("Invalid billing auth token expiry claim.")
        exp_epoch = int(parts[10])
        if exp_epoch < (now_epoch - EXPIRY_PAST_GRACE_SECONDS):
            raise CreditLedgerAuthError("Billing auth token has expired.")
        if exp_epoch > (now_epoch + EXPIRY_FUTURE_MAX_SECONDS):
            raise CreditLedgerAuthError("Billing auth token exceeds maximum allowed lifetime.")

        return key_id, parts

    def verify_runtime_claims(
        self,
        token: str,
        *,
        expected_operation: str,
        organization_id: uuid.UUID,
        credit_account_id: uuid.UUID,
        billing_period_id: uuid.UUID,
        pool_type: str,
        amount_credits: int,
        idempotency_key: str,
        generation_task_id: uuid.UUID | None,
        provider: str,
        model_name: str,
        conversion_version: str,
    ) -> str:
        key_id, p = self.verify_envelope(
            token, expected_audience=AUDIENCE_RUNTIME, expected_operation=expected_operation
        )
        _assert_uuid_claim_eq(p[4], organization_id, nullable=False, field_name="organization_id")
        _assert_uuid_claim_eq(p[5], credit_account_id, nullable=False, field_name="credit_account_id")
        _assert_uuid_claim_eq(p[6], billing_period_id, nullable=False, field_name="billing_period_id")
        _assert_text_claim_eq(p[7], pool_type, nullable=False, field_name="pool_type")
        _assert_int_claim_eq(p[8], amount_credits, nullable=False, field_name="amount_credits")
        _assert_text_claim_eq(p[9], idempotency_key, nullable=False, field_name="idempotency_key")
        _assert_uuid_claim_eq(p[11], generation_task_id, nullable=True, field_name="generation_task_id")
        _assert_text_claim_eq(p[12], provider, nullable=False, field_name="provider")
        _assert_text_claim_eq(p[13], model_name, nullable=False, field_name="model_name")
        _assert_text_claim_eq(p[14], conversion_version, nullable=False, field_name="conversion_version")
        return key_id

    def verify_admin_claims(
        self,
        token: str,
        *,
        expected_operation: str,
        organization_id: uuid.UUID,
        credit_account_id: uuid.UUID | None,
        billing_period_id: uuid.UUID,
        pool_type: str,
        amount_credits: int | None,
        idempotency_key: str,
        reverses_entry_id: uuid.UUID | None,
        reason: str | None,
        actor_user_id: uuid.UUID,
    ) -> str:
        key_id, p = self.verify_envelope(
            token, expected_audience=AUDIENCE_ADMIN, expected_operation=expected_operation
        )
        acct_nullable = expected_operation == "provision"
        amt_nullable = expected_operation in ("provision", "expiry", "reversal")
        rev_nullable = expected_operation != "reversal"
        reason_nullable = expected_operation in ("provision", "expiry")

        _assert_uuid_claim_eq(p[4], organization_id, nullable=False, field_name="organization_id")
        _assert_uuid_claim_eq(p[5], credit_account_id, nullable=acct_nullable, field_name="credit_account_id")
        _assert_uuid_claim_eq(p[6], billing_period_id, nullable=False, field_name="billing_period_id")
        _assert_text_claim_eq(p[7], pool_type, nullable=False, field_name="pool_type")
        _assert_int_claim_eq(p[8], amount_credits, nullable=amt_nullable, field_name="amount_credits")
        _assert_text_claim_eq(p[9], idempotency_key, nullable=False, field_name="idempotency_key")
        _assert_uuid_claim_eq(p[11], reverses_entry_id, nullable=rev_nullable, field_name="reverses_entry_id")

        if reason is None:
            if not reason_nullable or p[12] != "-":
                raise CreditLedgerAuthError("Auth claim mismatch for reason_sha256.")
        else:
            if not CANONICAL_SHA256_HEX_PATTERN.match(p[12]) or p[12] != sha256_hex(reason):
                raise CreditLedgerAuthError("Auth claim mismatch for reason_sha256.")

        _assert_uuid_claim_eq(p[13], actor_user_id, nullable=False, field_name="actor_user_id")
        return key_id

    def verify_read_claims(
        self,
        token: str,
        *,
        expected_operation: str,
        organization_id: uuid.UUID,
        credit_account_id: uuid.UUID,
        billing_period_id: uuid.UUID,
        pool_type: str,
        limit: int,
        offset: int,
    ) -> str:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < MIN_PAGE_LIMIT or limit > MAX_PAGE_LIMIT:
            raise CreditLedgerValidationError(f"limit must be within {MIN_PAGE_LIMIT}..{MAX_PAGE_LIMIT}.")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < MIN_PAGE_OFFSET or offset > MAX_PAGE_OFFSET:
            raise CreditLedgerValidationError(f"offset must be within {MIN_PAGE_OFFSET}..{MAX_PAGE_OFFSET}.")

        key_id, p = self.verify_envelope(
            token, expected_audience=AUDIENCE_READ, expected_operation=expected_operation
        )
        _assert_uuid_claim_eq(p[4], organization_id, nullable=False, field_name="organization_id")
        _assert_uuid_claim_eq(p[5], credit_account_id, nullable=False, field_name="credit_account_id")
        _assert_uuid_claim_eq(p[6], billing_period_id, nullable=False, field_name="billing_period_id")
        _assert_text_claim_eq(p[7], pool_type, nullable=False, field_name="pool_type")
        _assert_int_claim_eq(p[8], limit, nullable=False, field_name="limit")
        _assert_int_claim_eq(p[9], offset, nullable=False, field_name="offset")
        return key_id
