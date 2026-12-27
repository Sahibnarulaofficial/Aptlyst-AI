"""Authoritative persisted system billing principal model (Stage F.6.4.4.2).

Security invariants:
- No ordinary application user, `anon`, `authenticated`, or `aptlyst_app` role
  may create, elevate, modify, or delete system billing principals.
- `aptlyst_billing` receives read-only (`SELECT`) access under RLS strictly for
  runtime authorization checks.
- Environment isolation is enforced on every principal row (`test` vs `live`).
- Revocation is modeled explicitly via `status = 'revoked'` + `revoked_at`
  and takes effect on the very next event processed.
"""

from __future__ import annotations

from datetime import datetime
import uuid

from sqlalchemy import CheckConstraint, DateTime, Index, String, Text, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class SystemBillingPrincipal(Base):
    """Persisted, revocable system identity authorized for billing lifecycle operations."""

    __tablename__ = "system_billing_principals"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    principal_type: Mapped[str] = mapped_column(String(64), nullable=False)
    designated_role: Mapped[str] = mapped_column(String(64), nullable=False)
    environment: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=text("'active'")
    )
    description: Mapped[str] = mapped_column(Text, nullable=False)
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    revoked_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    revocation_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "id <> '00000000-0000-0000-0000-000000000000'::uuid",
            name="ck_system_billing_principals_non_nil_id",
        ),
        CheckConstraint(
            "principal_type IN ('razorpay_test_bridge_worker', 'billing_lifecycle_worker')",
            name="ck_system_billing_principals_type",
        ),
        CheckConstraint(
            "designated_role IN ('razorpay_test_bridge_worker', 'billing_lifecycle_worker')",
            name="ck_system_billing_principals_role",
        ),
        CheckConstraint(
            "environment IN ('test', 'live')",
            name="ck_system_billing_principals_env",
        ),
        CheckConstraint(
            "status IN ('active', 'revoked')",
            name="ck_system_billing_principals_status",
        ),
        CheckConstraint(
            "(status = 'active' AND revoked_at IS NULL) OR "
            "(status = 'revoked' AND revoked_at IS NOT NULL)",
            name="ck_system_billing_principals_revocation_state",
        ),
        CheckConstraint(
            "length(trim(description)) > 0",
            name="ck_system_billing_principals_description_non_empty",
        ),
        CheckConstraint(
            "length(trim(created_by)) > 0",
            name="ck_system_billing_principals_created_by_non_empty",
        ),
        Index(
            "ix_system_billing_principals_env_status",
            "id",
            "environment",
            "status",
        ),
    )
