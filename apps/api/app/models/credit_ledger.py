"""SQLAlchemy models for the Stage 3C.1.2B credit ledger database foundation.

Establishes:
- `CreditAccount`: organization/billing-period/pool-scoped credit balance account
  with strict non-negative and zero-stranded-credit invariants.
- `CreditLedgerEntry`: strictly append-only financial credit ledger supporting the
  9 canonical event types with composite identity and single-reversal protection.
- `CreditAccountLifecycleEvent`: strictly append-only lifecycle audit table for
  provisioning, zero-balance expiry, positive-balance expiry (1:1 deferred with
  `credit_ledger_entries`), and final settlement closure.

Security model (Stage 3C.1.2B.1.8):
- All three tables have PostgreSQL RLS enabled with NO policies (default-deny).
- No direct SELECT/INSERT/UPDATE/DELETE/TRUNCATE privileges are granted to
  PUBLIC, anon, authenticated, aptlyst_app, aptlyst_billing, or service_role.
- Access RPCs and HMAC authentication are intentionally deferred to a subsequent stage.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

CREDIT_ACCOUNT_STATUSES: tuple[str, ...] = ("active", "closing", "closed")
CREDIT_LEDGER_ENTRY_TYPES: tuple[str, ...] = (
    "trial_grant",
    "renewal_grant",
    "reserve",
    "consume",
    "release",
    "release_and_expire",
    "expiry",
    "overrun",
    "reversal",
)
CREDIT_LIFECYCLE_EVENT_TYPES: tuple[str, ...] = (
    "provisioned",
    "expired_to_closing",
    "expired_to_closed",
    "closed_on_final_settlement",
)


class CreditAccount(Base):
    """Organization, billing-period, and pool-scoped managed credit balance account."""

    __tablename__ = "credit_accounts"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    billing_period_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organization_billing_periods.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    pool_type: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="active", server_default="active"
    )
    granted_credits: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    consumed_credits: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    reserved_credits: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    expired_credits: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    absorbed_overrun_credits: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    expired_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    expiry_idempotency_key: Mapped[str | None] = mapped_column(
        String(128), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    __table_args__ = (
        UniqueConstraint(
            "id",
            "organization_id",
            "billing_period_id",
            "pool_type",
            name="uq_credit_accounts_identity",
        ),
        UniqueConstraint(
            "organization_id",
            "billing_period_id",
            "pool_type",
            name="uq_credit_accounts_org_period_pool",
        ),
        CheckConstraint(
            "length(trim(pool_type)) > 0",
            name="ck_credit_accounts_pool_type_non_empty",
        ),
        CheckConstraint(
            "status IN ('active', 'closing', 'closed')",
            name="ck_credit_accounts_status",
        ),
        CheckConstraint(
            "granted_credits >= 0 AND consumed_credits >= 0 "
            "AND reserved_credits >= 0 AND expired_credits >= 0 "
            "AND absorbed_overrun_credits >= 0",
            name="ck_credit_accounts_counters_non_negative",
        ),
        CheckConstraint(
            "granted_credits >= consumed_credits + reserved_credits + expired_credits",
            name="ck_credit_accounts_available_non_negative",
        ),
        CheckConstraint(
            "status = 'active' OR "
            "(granted_credits - consumed_credits - reserved_credits - expired_credits) = 0",
            name="ck_credit_accounts_non_active_zero_available",
        ),
        CheckConstraint(
            "status <> 'closed' OR reserved_credits = 0",
            name="ck_credit_accounts_closed_zero_reserved",
        ),
        Index(
            "uq_credit_accounts_org_expiry_idem",
            "organization_id",
            "expiry_idempotency_key",
            unique=True,
            postgresql_where=text("expiry_idempotency_key IS NOT NULL"),
        ),
    )


class CreditLedgerEntry(Base):
    """Strictly append-only financial credit ledger entry."""

    __tablename__ = "credit_ledger_entries"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    credit_account_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, index=True
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, index=True
    )
    billing_period_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, index=True
    )
    pool_type: Mapped[str] = mapped_column(String(32), nullable=False)
    entry_type: Mapped[str] = mapped_column(String(24), nullable=False)
    amount_credits: Mapped[int] = mapped_column(BigInteger, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    # Intentionally retained without a cascading/set-null FK to preserve strict append-only immutability.
    generation_task_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True, index=True
    )
    reverses_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    model_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    conversion_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    reconciliation_required: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # References auth.users.id (Supabase Auth); no cross-schema FK per repo convention.
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["credit_account_id", "organization_id", "billing_period_id", "pool_type"],
            [
                "credit_accounts.id",
                "credit_accounts.organization_id",
                "credit_accounts.billing_period_id",
                "credit_accounts.pool_type",
            ],
            ondelete="RESTRICT",
            name="fk_credit_ledger_account_full_identity",
        ),
        UniqueConstraint(
            "id",
            "credit_account_id",
            "organization_id",
            "billing_period_id",
            "pool_type",
            name="uq_credit_ledger_full_identity",
        ),
        UniqueConstraint(
            "organization_id",
            "idempotency_key",
            name="uq_credit_ledger_org_idempotency_key",
        ),
        ForeignKeyConstraint(
            [
                "reverses_entry_id",
                "credit_account_id",
                "organization_id",
                "billing_period_id",
                "pool_type",
            ],
            [
                "credit_ledger_entries.id",
                "credit_ledger_entries.credit_account_id",
                "credit_ledger_entries.organization_id",
                "credit_ledger_entries.billing_period_id",
                "credit_ledger_entries.pool_type",
            ],
            ondelete="RESTRICT",
            name="fk_credit_ledger_reverses_full_identity",
        ),
        CheckConstraint(
            "entry_type IN ("
            "'trial_grant', 'renewal_grant', 'reserve', 'consume', "
            "'release', 'release_and_expire', 'expiry', 'overrun', 'reversal'"
            ")",
            name="ck_credit_ledger_entry_type",
        ),
        CheckConstraint(
            "amount_credits > 0",
            name="ck_credit_ledger_amount_positive",
        ),
        CheckConstraint(
            "length(trim(idempotency_key)) > 0",
            name="ck_credit_ledger_idempotency_non_empty",
        ),
        CheckConstraint(
            "(entry_type = 'reversal' AND reverses_entry_id IS NOT NULL AND reverses_entry_id <> id) "
            "OR (entry_type <> 'reversal' AND reverses_entry_id IS NULL)",
            name="ck_credit_ledger_reversal_pairing",
        ),
        Index(
            "uq_credit_ledger_single_reversal",
            "reverses_entry_id",
            unique=True,
            postgresql_where=text("entry_type = 'reversal'"),
        ),
        Index(
            "ix_credit_ledger_account_created",
            "credit_account_id",
            "created_at",
            "id",
        ),
    )


class CreditAccountLifecycleEvent(Base):
    """Strictly append-only lifecycle audit event for credit accounts."""

    __tablename__ = "credit_account_lifecycle_events"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, index=True
    )
    credit_account_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, index=True
    )
    billing_period_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, index=True
    )
    pool_type: Mapped[str] = mapped_column(String(32), nullable=False)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    previous_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    new_status: Mapped[str] = mapped_column(String(16), nullable=False)
    expired_amount: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    ledger_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    context_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    auth_key_id: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_role: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["credit_account_id", "organization_id", "billing_period_id", "pool_type"],
            [
                "credit_accounts.id",
                "credit_accounts.organization_id",
                "credit_accounts.billing_period_id",
                "credit_accounts.pool_type",
            ],
            ondelete="RESTRICT",
            name="fk_lifecycle_account_full_identity",
        ),
        ForeignKeyConstraint(
            [
                "ledger_entry_id",
                "credit_account_id",
                "organization_id",
                "billing_period_id",
                "pool_type",
            ],
            [
                "credit_ledger_entries.id",
                "credit_ledger_entries.credit_account_id",
                "credit_ledger_entries.organization_id",
                "credit_ledger_entries.billing_period_id",
                "credit_ledger_entries.pool_type",
            ],
            ondelete="RESTRICT",
            name="fk_lifecycle_ledger_full_identity",
        ),
        UniqueConstraint(
            "organization_id",
            "idempotency_key",
            name="uq_credit_lifecycle_org_idempotency",
        ),
        CheckConstraint(
            "event_type IN ("
            "'provisioned', 'expired_to_closing', 'expired_to_closed', 'closed_on_final_settlement'"
            ")",
            name="ck_lifecycle_event_type",
        ),
        CheckConstraint(
            "previous_status IS NULL OR previous_status IN ('active', 'closing', 'closed')",
            name="ck_lifecycle_previous_status",
        ),
        CheckConstraint(
            "new_status IN ('active', 'closing', 'closed')",
            name="ck_lifecycle_new_status",
        ),
        CheckConstraint(
            "expired_amount >= 0",
            name="ck_lifecycle_expired_amount_non_negative",
        ),
        CheckConstraint(
            "(expired_amount > 0 AND ledger_entry_id IS NOT NULL) "
            "OR (expired_amount = 0 AND ledger_entry_id IS NULL)",
            name="ck_lifecycle_expiry_ledger_link",
        ),
        CheckConstraint(
            "length(trim(idempotency_key)) > 0",
            name="ck_lifecycle_idempotency_non_empty",
        ),
        Index(
            "uq_credit_lifecycle_single_ledger_entry",
            "ledger_entry_id",
            unique=True,
            postgresql_where=text("ledger_entry_id IS NOT NULL"),
        ),
        Index(
            "ix_credit_lifecycle_account_created",
            "credit_account_id",
            "created_at",
            "id",
        ),
    )
