"""SQLAlchemy models for Stage F.6.3 commercial lifecycle policies.

Additive, default-deny tables preserving existing ledger invariants:
- `BillingRefundApproval`: explicit support-approved refund provenance.
- `CreditLedgerReversal`: append-only partial/cumulative credit reversal records
  with balance-adjustment and reconciliation shortfall tracking.
- `BillingDispute`: payment-provider-independent dispute/chargeback records.
"""

from __future__ import annotations

from datetime import datetime
import uuid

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
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class BillingRefundApproval(Base):
    """Explicit support-approved refund authorization (never auto-approved)."""

    __tablename__ = "billing_refund_approvals"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    refund_scope: Mapped[str] = mapped_column(String(32), nullable=False)
    target_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    requested_amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    approved_amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    approved_by_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="approved", server_default="approved"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "idempotency_key",
            name="uq_billing_refund_approvals_org_idem",
        ),
        CheckConstraint(
            "refund_scope IN ('subscription', 'purchased_credits', 'session_pack')",
            name="ck_billing_refund_approvals_scope",
        ),
        CheckConstraint(
            "requested_amount >= 0 AND approved_amount >= 0 AND approved_amount <= requested_amount",
            name="ck_billing_refund_approvals_amounts",
        ),
        CheckConstraint(
            "length(trim(reason)) > 0",
            name="ck_billing_refund_approvals_reason_non_empty",
        ),
        CheckConstraint(
            "status IN ('approved', 'applied')",
            name="ck_billing_refund_approvals_status",
        ),
    )


class CreditLedgerReversal(Base):
    """Append-only partial/cumulative credit reversal ledger entry with shortfall tracking."""

    __tablename__ = "credit_ledger_reversals"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    credit_account_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, index=True
    )
    billing_period_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, index=True
    )
    pool_type: Mapped[str] = mapped_column(String(32), nullable=False)
    original_entry_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, index=True
    )
    requested_amount_credits: Mapped[int] = mapped_column(BigInteger, nullable=False)
    applied_amount_credits: Mapped[int] = mapped_column(BigInteger, nullable=False)
    shortfall_amount_credits: Mapped[int] = mapped_column(BigInteger, nullable=False)
    account_status_at_reversal: Mapped[str] = mapped_column(String(16), nullable=False)
    reconciliation_required: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    actor_user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    approval_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("billing_refund_approvals.id", ondelete="RESTRICT"),
        nullable=True,
    )
    auth_key_id: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_role: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["original_entry_id", "credit_account_id", "organization_id", "billing_period_id", "pool_type"],
            [
                "credit_ledger_entries.id",
                "credit_ledger_entries.credit_account_id",
                "credit_ledger_entries.organization_id",
                "credit_ledger_entries.billing_period_id",
                "credit_ledger_entries.pool_type",
            ],
            ondelete="RESTRICT",
            name="fk_credit_reversals_original_entry_identity",
        ),
        UniqueConstraint(
            "organization_id",
            "idempotency_key",
            name="uq_credit_reversals_org_idem",
        ),
        CheckConstraint(
            "requested_amount_credits > 0 AND applied_amount_credits >= 0 "
            "AND shortfall_amount_credits >= 0 "
            "AND requested_amount_credits = applied_amount_credits + shortfall_amount_credits",
            name="ck_credit_reversals_amount_balance",
        ),
        CheckConstraint(
            "account_status_at_reversal IN ('active', 'closing', 'closed')",
            name="ck_credit_reversals_acct_status",
        ),
        CheckConstraint(
            "length(trim(reason)) > 0",
            name="ck_credit_reversals_reason_non_empty",
        ),
        Index(
            "ix_credit_reversals_original_entry",
            "original_entry_id",
            "created_at",
        ),
    )


class BillingDispute(Base):
    """Payment-provider-independent chargeback / dispute record."""

    __tablename__ = "billing_disputes"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    subscription_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("subscriptions.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    provider_dispute_id: Mapped[str] = mapped_column(String(128), nullable=False)
    environment: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="open", server_default="open"
    )
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    frozen_credit_micros: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    frozen_sessions: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    opened_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    resolved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "idempotency_key",
            name="uq_billing_disputes_org_idem",
        ),
        UniqueConstraint(
            "provider",
            "environment",
            "provider_dispute_id",
            name="uq_billing_disputes_provider_ref",
        ),
        CheckConstraint(
            "environment IN ('test', 'live')",
            name="ck_billing_disputes_env",
        ),
        CheckConstraint(
            "status IN ('open', 'won', 'lost')",
            name="ck_billing_disputes_status",
        ),
        CheckConstraint(
            "frozen_credit_micros >= 0 AND frozen_sessions >= 0",
            name="ck_billing_disputes_frozen_non_neg",
        ),
        CheckConstraint(
            "length(trim(reason)) > 0",
            name="ck_billing_disputes_reason_non_empty",
        ),
    )
