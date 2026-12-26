"""Append-only purchase provenance model for prepaid session packs (Stage F.5.5.4C).

Stores immutable audit events for every prepaid session-pack grant, separate
from the Aptlyst Credit ledger and purchased AI credit lifecycle.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

PREPAID_SESSION_PACK_EVENT_TYPES: tuple[str, ...] = ("purchase_granted",)


class PrepaidSessionPackEvent(Base):
    """Append-only provenance row for a prepaid session-pack purchase grant.

    Security invariants:
    - PostgreSQL RLS enabled with zero permissive policies for runtime/public roles.
    - UPDATE and DELETE blocked by `billing_ledger.prevent_append_only_mutation()`.
    - Composite FK binds `(pack_id, organization_id)` to `prepaid_session_packs`.
    - Separate from Aptlyst Credits; prepaid session packs never auto-expire on
      subscription inactivity.
    """

    __tablename__ = "prepaid_session_pack_events"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    pack_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, index=True
    )
    subscription_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("subscriptions.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    billing_period_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organization_billing_periods.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    event_type: Mapped[str] = mapped_column(
        String(32), nullable=False, default="purchase_granted", server_default="purchase_granted"
    )
    granted_sessions: Mapped[int] = mapped_column(BigInteger, nullable=False)
    purchase_reference: Mapped[str] = mapped_column(String(128), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    actor_user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    auth_key_id: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_role: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["pack_id", "organization_id"],
            ["prepaid_session_packs.id", "prepaid_session_packs.organization_id"],
            ondelete="RESTRICT",
            name="fk_prepaid_pack_events_pack_identity",
        ),
        UniqueConstraint(
            "organization_id",
            "idempotency_key",
            name="uq_prepaid_pack_events_org_idem",
        ),
        UniqueConstraint(
            "organization_id",
            "purchase_reference",
            name="uq_prepaid_pack_events_org_ref",
        ),
        CheckConstraint(
            "event_type IN ('purchase_granted')",
            name="ck_prepaid_pack_events_type",
        ),
        CheckConstraint(
            "granted_sessions > 0",
            name="ck_prepaid_pack_events_positive_qty",
        ),
        CheckConstraint(
            "length(trim(purchase_reference)) > 0",
            name="ck_prepaid_pack_events_ref_non_empty",
        ),
        CheckConstraint(
            "length(trim(idempotency_key)) > 0",
            name="ck_prepaid_pack_events_idem_non_empty",
        ),
    )
