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


class SupportOperator(Base):
    """Persisted, revocable human support operator identity (distinct from worker principals)."""

    __tablename__ = "support_operators"

    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="active", server_default="active"
    )
    description: Mapped[str] = mapped_column(Text, nullable=False)
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    revoked_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    revocation_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "user_id <> '00000000-0000-0000-0000-000000000000'::uuid",
            name="ck_support_operators_non_nil_user_id",
        ),
        CheckConstraint(
            "role IN ('support_admin', 'billing_operator')",
            name="ck_support_operators_role",
        ),
        CheckConstraint(
            "status IN ('active', 'revoked')",
            name="ck_support_operators_status",
        ),
        CheckConstraint(
            "(status = 'active' AND revoked_at IS NULL) OR "
            "(status = 'revoked' AND revoked_at IS NOT NULL)",
            name="ck_support_operators_revocation_state",
        ),
        CheckConstraint(
            "length(trim(description)) > 0",
            name="ck_support_operators_description_non_empty",
        ),
        CheckConstraint(
            "length(trim(created_by)) > 0",
            name="ck_support_operators_created_by_non_empty",
        ),
    )


class SupportBillingAuditLog(Base):
    """Append-only, tenant-safe audit record for support refund and dispute actions."""

    __tablename__ = "support_billing_audit_logs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    support_actor_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    support_actor_role: Mapped[str] = mapped_column(String(32), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    decision: Mapped[str] = mapped_column(String(32), nullable=False)
    target_type: Mapped[str] = mapped_column(String(32), nullable=False)
    target_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    previous_state: Mapped[str | None] = mapped_column(String(64), nullable=True)
    resulting_state: Mapped[str] = mapped_column(String(64), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    reference_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "idempotency_key",
            name="uq_support_audit_org_idem",
        ),
        CheckConstraint(
            "support_actor_role IN ('support_admin', 'billing_operator')",
            name="ck_support_audit_role",
        ),
        CheckConstraint(
            "decision IN ('pending_review', 'approved', 'rejected', "
            "'awaiting_external_execution', 'completed', 'failed')",
            name="ck_support_audit_decision",
        ),
        CheckConstraint(
            "target_type IN ('subscription', 'purchased_credits', 'session_pack', "
            "'dispute', 'refund_approval')",
            name="ck_support_audit_target_type",
        ),
        CheckConstraint(
            "length(trim(action)) > 0 AND length(trim(resulting_state)) > 0 "
            "AND length(trim(reason)) > 0",
            name="ck_support_audit_non_empty_text",
        ),
        Index(
            "ix_support_billing_audit_logs_target",
            "target_type",
            "target_id",
        ),
    )
