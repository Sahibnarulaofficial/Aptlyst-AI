"""SQLAlchemy model for durable internal billing-event identity (Stage F.5.4).

Establishes:
- `InternalBillingEventRecord` (`public.internal_billing_events`): durable,
  tenant- and environment-scoped billing-event deduplication and audit table.
  Enforces unique event identity on:
      (organization_id, environment, source, idempotency_key)
  and stores canonical SHA-256 payload digest (`payload_sha256`) so replays
  with identical payloads are distinguishable from conflicting payload reuse.

Security invariants:
- PostgreSQL RLS enabled with zero permissive policies (default-deny).
- Zero direct privileges granted to PUBLIC, anon, authenticated, service_role,
  aptlyst_app, or aptlyst_billing.
- No sensitive payment credentials, card data, or raw secrets stored.
"""

from __future__ import annotations

from datetime import datetime
import uuid

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

INTERNAL_BILLING_EVENT_ENVIRONMENTS: tuple[str, ...] = ("test", "live")
INTERNAL_BILLING_EVENT_STATUSES: tuple[str, ...] = (
    "received",
    "processing",
    "applied",
    "failed_retryable",
    "dead_letter",
    "conflicting_payload",
)


class InternalBillingEventRecord(Base):
    """Durable, tenant-scoped billing event identity and payload-hash record."""

    __tablename__ = "internal_billing_events"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    subscription_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("subscriptions.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    environment: Mapped[str] = mapped_column(String(16), nullable=False)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="received",
        server_default="received",
    )
    attempts: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    effective_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    lease_token: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    next_retry_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    processed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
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
            "organization_id",
            "environment",
            "source",
            "idempotency_key",
            name="uq_internal_billing_events_identity",
        ),
        CheckConstraint(
            "environment IN ('test', 'live')",
            name="ck_internal_billing_events_environment",
        ),
        CheckConstraint(
            "length(trim(source)) > 0",
            name="ck_internal_billing_events_source_non_empty",
        ),
        CheckConstraint(
            "length(trim(idempotency_key)) > 0",
            name="ck_internal_billing_events_idempotency_non_empty",
        ),
        CheckConstraint(
            "length(trim(event_type)) > 0",
            name="ck_internal_billing_events_event_type_non_empty",
        ),
        CheckConstraint(
            "payload_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_internal_billing_events_payload_sha256_hex",
        ),
        CheckConstraint(
            "status IN ('received', 'processing', 'applied', "
            "'failed_retryable', 'dead_letter', 'conflicting_payload')",
            name="ck_internal_billing_events_status",
        ),
        CheckConstraint(
            "attempts >= 0",
            name="ck_internal_billing_events_attempts_non_negative",
        ),
        CheckConstraint(
            "(status = 'processing' AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL) "
            "OR (status != 'processing' AND lease_token IS NULL AND lease_expires_at IS NULL)",
            name="ck_internal_billing_events_lease_pairing",
        ),
        CheckConstraint(
            "processed_at IS NULL OR status IN ('applied', 'dead_letter', 'conflicting_payload')",
            name="ck_internal_billing_events_processed_at_terminal",
        ),
        CheckConstraint(
            "next_retry_at IS NULL OR status = 'failed_retryable'",
            name="ck_internal_billing_events_next_retry_state",
        ),
        Index(
            "ix_internal_billing_events_org_status",
            "organization_id",
            "status",
        ),
        Index(
            "ix_internal_billing_events_env_created",
            "environment",
            "created_at",
        ),
        Index(
            "ix_internal_billing_events_claimable",
            "status",
            "next_retry_at",
            "lease_expires_at",
            postgresql_where=text("status IN ('received', 'failed_retryable', 'processing')"),
        ),
    )


class InternalBillingEventConflictRecord(Base):
    """Append-only audit table for conflicting payload reuse on an existing billing event."""

    __tablename__ = "internal_billing_event_conflicts"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    original_event_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("internal_billing_events.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    original_payload_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    incoming_payload_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    detected_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    conflict_reason: Mapped[str] = mapped_column(String(128), nullable=False)
    source_reference: Mapped[str | None] = mapped_column(String(128), nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "original_event_id",
            "incoming_payload_sha256",
            name="uq_ibe_conflicts_event_incoming",
        ),
        CheckConstraint(
            "original_payload_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_ibe_conflicts_orig_sha256_hex",
        ),
        CheckConstraint(
            "incoming_payload_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_ibe_conflicts_incoming_sha256_hex",
        ),
        CheckConstraint(
            "incoming_payload_sha256 <> original_payload_sha256",
            name="ck_ibe_conflicts_hashes_differ",
        ),
        CheckConstraint(
            "length(trim(conflict_reason)) > 0",
            name="ck_ibe_conflicts_reason_non_empty",
        ),
        Index(
            "ix_ibe_conflicts_org_detected",
            "organization_id",
            "detected_at",
        ),
    )
