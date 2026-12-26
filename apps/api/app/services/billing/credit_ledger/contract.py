"""Canonical contract constants, schemas, and exceptions for the Credit Ledger RPC layer.

Matches Alembic migration `f9a0b1c2d3e8` (Stage 3C.1.2C.2) byte-for-byte.
Do NOT modify token formats, audiences, expiry bounds, or retry semantics here
without a corresponding approved database migration.
"""

from __future__ import annotations

from datetime import datetime
import enum
import re
from typing import Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field

# ---------------------------------------------------------------------------
# Token format & audience contract (matches f9a0b1c2d3e8)
# ---------------------------------------------------------------------------
TOKEN_VERSION: str = "v1"

AUDIENCE_RUNTIME: str = "aptlyst-billing-runtime"
AUDIENCE_ADMIN: str = "aptlyst-billing-admin"
AUDIENCE_READ: str = "aptlyst-billing-read"

ALL_AUDIENCES: frozenset[str] = frozenset(
    {AUDIENCE_RUNTIME, AUDIENCE_ADMIN, AUDIENCE_READ}
)

RUNTIME_OPERATIONS: frozenset[str] = frozenset(
    {"reserve", "consume", "release", "overrun"}
)
ADMIN_OPERATIONS: frozenset[str] = frozenset(
    {"provision", "trial_grant", "renewal_grant", "expiry", "reversal"}
)
READ_OPERATIONS: frozenset[str] = frozenset(
    {"list_ledger", "list_lifecycle", "list_accounts"}
)

AUDIENCE_SEGMENT_COUNTS: dict[str, int] = {
    AUDIENCE_RUNTIME: 15,
    AUDIENCE_ADMIN: 14,
    AUDIENCE_READ: 11,
}

# Approved database wall-clock (`clock_timestamp()`) verification window.
EXPIRY_PAST_GRACE_SECONDS: int = 5
EXPIRY_FUTURE_MAX_SECONDS: int = 65

# Key validation rules matching `billing_ledger.hmac_keys`.
KEY_ID_PATTERN: re.Pattern[str] = re.compile(r"\A[A-Za-z0-9_-]{1,32}\Z")
CANONICAL_UUID_PATTERN: re.Pattern[str] = re.compile(
    r"\A[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z"
)
CANONICAL_NONNEG_INT_PATTERN: re.Pattern[str] = re.compile(r"\A(0|[1-9][0-9]*)\Z")
CANONICAL_POS_INT_PATTERN: re.Pattern[str] = re.compile(r"\A[1-9][0-9]*\Z")
CANONICAL_SHA256_HEX_PATTERN: re.Pattern[str] = re.compile(r"\A[0-9a-f]{64}\Z")
MIN_SECRET_BYTES: int = 32
HMAC_SHA256_DIGEST_BYTES: int = 32

ALLOWED_KEY_STATUSES: frozenset[str] = frozenset({"active", "rotating", "revoked"})

# Read RPC pagination bounds (strict — never silently clamped).
MIN_PAGE_LIMIT: int = 1
MAX_PAGE_LIMIT: int = 1000
MIN_PAGE_OFFSET: int = 0
MAX_PAGE_OFFSET: int = 100_000

# Account discovery RPC pagination bounds (matches migration a0b1c2d3e4f9).
MIN_DISCOVERY_LIMIT: int = 1
MAX_DISCOVERY_LIMIT: int = 100
MIN_DISCOVERY_OFFSET: int = 0
MAX_DISCOVERY_OFFSET: int = 10_000

# ---------------------------------------------------------------------------
# Retry & idempotency contract (Stage 3C.1.2A.15)
# ---------------------------------------------------------------------------
MAX_RETRY_ATTEMPTS: int = 4
BASE_RETRY_DELAY_MS: float = 25.0
MAX_RETRY_DELAY_MS: float = 400.0
RETRYABLE_SQLSTATES: frozenset[str] = frozenset({"40001", "40P01"})
IDEMPOTENCY_SNAPSHOT_RETRY_MARKER: str = "IDEMPOTENCY_SNAPSHOT_RETRY"

APPROVED_IDEMPOTENCY_CONSTRAINTS: frozenset[str] = frozenset(
    {
        "uq_credit_ledger_org_idempotency_key",
        "uq_credit_lifecycle_org_idempotency",
        "uq_credit_accounts_org_period_pool",
    }
)


# ---------------------------------------------------------------------------
# Application-level exception hierarchy (sanitized — never include secrets/tokens)
# ---------------------------------------------------------------------------
class CreditLedgerErrorCode(str, enum.Enum):
    AUTH_FAILED = "AUTH_FAILED"
    KEY_UNAVAILABLE = "KEY_UNAVAILABLE"
    VALIDATION_ERROR = "VALIDATION_ERROR"
    TENANT_CONTEXT_REQUIRED = "TENANT_CONTEXT_REQUIRED"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
    UNIQUE_VIOLATION = "UNIQUE_VIOLATION"
    INVARIANT_VIOLATION = "INVARIANT_VIOLATION"
    NOT_FOUND = "NOT_FOUND"
    RESPONSE_INVALID = "RESPONSE_INVALID"
    TRANSIENT_DB_CONTENTION_EXHAUSTED = "TRANSIENT_DB_CONTENTION_EXHAUSTED"
    DATABASE_ERROR = "DATABASE_ERROR"


class CreditLedgerError(Exception):
    """Base sanitized exception for credit-ledger signing and RPC operations."""

    def __init__(
        self,
        message: str,
        *,
        code: CreditLedgerErrorCode = CreditLedgerErrorCode.DATABASE_ERROR,
        sqlstate: str | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.sqlstate = sqlstate
        self.request_id = request_id


class CreditLedgerAuthError(CreditLedgerError):
    def __init__(self, message: str, **kwargs: object) -> None:
        super().__init__(message, code=CreditLedgerErrorCode.AUTH_FAILED, **kwargs)  # type: ignore[arg-type]


class CreditLedgerKeyError(CreditLedgerError):
    def __init__(self, message: str, **kwargs: object) -> None:
        super().__init__(message, code=CreditLedgerErrorCode.KEY_UNAVAILABLE, **kwargs)  # type: ignore[arg-type]


class CreditLedgerValidationError(CreditLedgerError):
    def __init__(self, message: str, **kwargs: object) -> None:
        super().__init__(message, code=CreditLedgerErrorCode.VALIDATION_ERROR, **kwargs)  # type: ignore[arg-type]


class CreditLedgerTenantError(CreditLedgerError):
    def __init__(self, message: str, **kwargs: object) -> None:
        super().__init__(message, code=CreditLedgerErrorCode.TENANT_CONTEXT_REQUIRED, **kwargs)  # type: ignore[arg-type]


class CreditLedgerPermissionError(CreditLedgerError):
    def __init__(self, message: str, **kwargs: object) -> None:
        super().__init__(message, code=CreditLedgerErrorCode.PERMISSION_DENIED, **kwargs)  # type: ignore[arg-type]


class CreditLedgerIdempotencyConflictError(CreditLedgerError):
    def __init__(self, message: str, **kwargs: object) -> None:
        super().__init__(message, code=CreditLedgerErrorCode.IDEMPOTENCY_CONFLICT, **kwargs)  # type: ignore[arg-type]


class CreditLedgerUniqueViolationError(CreditLedgerError):
    def __init__(self, message: str, **kwargs: object) -> None:
        super().__init__(message, code=CreditLedgerErrorCode.UNIQUE_VIOLATION, **kwargs)  # type: ignore[arg-type]


class CreditLedgerInvariantError(CreditLedgerError):
    def __init__(self, message: str, **kwargs: object) -> None:
        super().__init__(message, code=CreditLedgerErrorCode.INVARIANT_VIOLATION, **kwargs)  # type: ignore[arg-type]


class CreditLedgerNotFoundError(CreditLedgerError):
    def __init__(self, message: str, **kwargs: object) -> None:
        super().__init__(message, code=CreditLedgerErrorCode.NOT_FOUND, **kwargs)  # type: ignore[arg-type]


class CreditLedgerResponseError(CreditLedgerError):
    def __init__(self, message: str, **kwargs: object) -> None:
        super().__init__(message, code=CreditLedgerErrorCode.RESPONSE_INVALID, **kwargs)  # type: ignore[arg-type]


class CreditLedgerTransientContentionError(CreditLedgerError):
    def __init__(
        self,
        message: str = "Transient database contention retry budget exhausted.",
        *,
        attempts: int = MAX_RETRY_ATTEMPTS,
        sqlstate: str | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(
            message,
            code=CreditLedgerErrorCode.TRANSIENT_DB_CONTENTION_EXHAUSTED,
            sqlstate=sqlstate,
            request_id=request_id,
        )
        self.attempts = attempts


# ---------------------------------------------------------------------------
# Server-verified tenant context (never construct from unverified client input)
# ---------------------------------------------------------------------------
class VerifiedTenantContext(BaseModel):
    """Represents a server-verified organization authorization context.

    Callers MUST construct this only from verified authentication/membership
    or authoritative server-side database resolution — never directly from
    arbitrary client-supplied UUIDs.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    organization_id: uuid.UUID
    source: Literal["membership_verified", "system_billing", "chatbot_owner_verified"]
    actor_user_id: uuid.UUID | None = None
    request_id: str | None = None


# ---------------------------------------------------------------------------
# Validated RPC response models (exact columns from e8f9a0b1c2d7)
# ---------------------------------------------------------------------------
class CreditAccountRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    id: uuid.UUID
    organization_id: uuid.UUID
    billing_period_id: uuid.UUID
    pool_type: str = Field(min_length=1, max_length=32)
    status: Literal["active", "closing", "closed"]
    granted_credits: int = Field(ge=0)
    consumed_credits: int = Field(ge=0)
    reserved_credits: int = Field(ge=0)
    expired_credits: int = Field(ge=0)
    absorbed_overrun_credits: int = Field(ge=0)
    expired_at: datetime | None = None
    expiry_idempotency_key: str | None = None
    created_at: datetime
    updated_at: datetime

    @property
    def available_credits(self) -> int:
        return (
            self.granted_credits
            - self.consumed_credits
            - self.reserved_credits
            - self.expired_credits
        )


class CreditLedgerEntryRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    id: uuid.UUID
    credit_account_id: uuid.UUID
    organization_id: uuid.UUID
    billing_period_id: uuid.UUID
    pool_type: str = Field(min_length=1, max_length=32)
    entry_type: Literal[
        "trial_grant",
        "renewal_grant",
        "reserve",
        "consume",
        "release",
        "release_and_expire",
        "expiry",
        "overrun",
        "reversal",
    ]
    amount_credits: int = Field(gt=0)
    idempotency_key: str = Field(min_length=1, max_length=128)
    generation_task_id: uuid.UUID | None = None
    reverses_entry_id: uuid.UUID | None = None
    provider: str | None = None
    model_name: str | None = None
    conversion_version: str | None = None
    reconciliation_required: bool = False
    reason: str | None = None
    actor_user_id: uuid.UUID | None = None
    created_at: datetime


class CreditLifecycleEventRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    id: uuid.UUID
    organization_id: uuid.UUID
    credit_account_id: uuid.UUID
    billing_period_id: uuid.UUID
    pool_type: str = Field(min_length=1, max_length=32)
    event_type: Literal[
        "provisioned",
        "expired_to_closing",
        "expired_to_closed",
        "closed_on_final_settlement",
    ]
    previous_status: Literal["active", "closing", "closed"] | None = None
    new_status: Literal["active", "closing", "closed"]
    expired_amount: int = Field(ge=0)
    ledger_entry_id: uuid.UUID | None = None
    idempotency_key: str = Field(min_length=1, max_length=128)
    context_fingerprint: str = Field(min_length=64, max_length=64)
    auth_key_id: str = Field(min_length=1, max_length=32)
    actor_role: str = Field(min_length=1, max_length=64)
    created_at: datetime


class CreditLedgerReversalRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    id: uuid.UUID
    organization_id: uuid.UUID
    credit_account_id: uuid.UUID
    billing_period_id: uuid.UUID
    pool_type: str = Field(min_length=1, max_length=32)
    original_entry_id: uuid.UUID
    requested_amount_credits: int = Field(gt=0)
    applied_amount_credits: int = Field(ge=0)
    shortfall_amount_credits: int = Field(ge=0)
    account_status_at_reversal: Literal["active", "closing", "closed"]
    reconciliation_required: bool = False
    idempotency_key: str = Field(min_length=1, max_length=128)
    reason: str = Field(min_length=1)
    actor_user_id: uuid.UUID
    approval_id: uuid.UUID | None = None
    auth_key_id: str = Field(min_length=1, max_length=32)
    actor_role: str = Field(min_length=1, max_length=64)
    created_at: datetime
