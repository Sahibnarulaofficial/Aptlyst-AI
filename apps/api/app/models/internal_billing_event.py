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
    )
