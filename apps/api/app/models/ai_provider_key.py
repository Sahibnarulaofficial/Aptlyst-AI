"""SQLAlchemy model for encrypted organization-level BYOK AI provider credentials."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    LargeBinary,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class OrganizationAIProviderKey(Base):
    """Encrypted organization-scoped BYOK API key record.

    Security invariants:
    - Plaintext keys are never persisted; only AES-256-GCM ciphertext, 12-byte nonce,
      wrapped DEK, and KEK version are stored.
    - Partial unique index `uq_org_active_ai_provider_key` enforces at most one
      active credential per `(organization_id, provider)` while allowing multiple
      revoked historical records.
    - `__repr__` intentionally omits all binary/cryptographic fields.
    """

    __tablename__ = "organization_ai_provider_keys"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    encrypted_secret: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    encrypted_dek: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    nonce: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    kek_version: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="active", server_default="active"
    )
    last_validated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # References auth.users.id (Supabase Auth); no cross-schema FK per repo convention.
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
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
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    def __repr__(self) -> str:
        return (
            f"OrganizationAIProviderKey(id={self.id!r}, "
            f"organization_id={self.organization_id!r}, "
            f"provider={self.provider!r}, status={self.status!r}, "
            f"kek_version={self.kek_version!r})"
        )

    __table_args__ = (
        UniqueConstraint(
            "id",
            "organization_id",
            "provider",
            name="uq_org_ai_provider_keys_identity",
        ),
        CheckConstraint(
            "provider IN ('openai', 'gemini', 'claude')",
            name="ck_org_ai_provider_keys_provider",
        ),
        CheckConstraint(
            "status IN ('active', 'revoked')",
            name="ck_org_ai_provider_keys_status",
        ),
        CheckConstraint(
            "octet_length(nonce) = 12",
            name="ck_org_ai_provider_keys_nonce_len",
        ),
        CheckConstraint(
            "length(trim(kek_version)) > 0",
            name="ck_org_ai_provider_keys_kek_ver",
        ),
        CheckConstraint(
            "(status = 'active' AND revoked_at IS NULL) OR "
            "(status = 'revoked' AND revoked_at IS NOT NULL)",
            name="ck_org_ai_provider_keys_revoked_at",
        ),
        Index(
            "uq_org_active_ai_provider_key",
            "organization_id",
            "provider",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
    )
