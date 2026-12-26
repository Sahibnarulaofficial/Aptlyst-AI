"""SQLAlchemy models for Stage F.3 database foundation.

Establishes:
- `ChatbotProviderConfig`: 1:1 chatbot-scoped provider/billing-mode configuration
  referencing organization-owned BYOK credentials via composite FK without storing
  or duplicating plaintext or encrypted secrets.
- `SessionAllowance`: monthly included visitor-session allowance scoped per
  `(organization_id, billing_period_id)`, separate from Aptlyst Credits.
- `PrepaidSessionPack`: purchased prepaid session packs preserved independently
  of subscription inactivity (inaccessible while inactive, never auto-expired on
  subscription pause/cancel).
- `ConversationSession`: billable visitor session started ONLY on the visitor's
  first message (never on widget open), enforcing at most one active session per
  conversation while retaining historical expired sessions.

Security invariants:
- All four tables enable PostgreSQL RLS with zero permissive policies (default-deny).
- Zero direct privileges granted to PUBLIC, anon, authenticated, service_role,
  aptlyst_app, or aptlyst_billing.
- No commercial allowances, pack sizes, or pack prices are hardcoded here.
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
    Index,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

CHATBOT_BILLING_MODES: tuple[str, ...] = ("managed", "byok")
CANONICAL_PROVIDER_IDS: tuple[str, ...] = ("openai", "gemini", "claude", "groq", "mock")
BYOK_PROVIDER_IDS: tuple[str, ...] = ("openai", "gemini", "claude")

SESSION_ALLOWANCE_STATUSES: tuple[str, ...] = ("active", "expired")
PREPAID_PACK_STATUSES: tuple[str, ...] = ("active", "exhausted", "voided")
CONVERSATION_SESSION_STATUSES: tuple[str, ...] = ("active", "expired")
CONVERSATION_SESSION_SOURCES: tuple[str, ...] = ("included_monthly", "prepaid_pack")


class ChatbotProviderConfig(Base):
    """1:1 chatbot-scoped provider and billing-mode configuration.

    Security invariants:
    - Never stores plaintext or duplicated encrypted credentials.
    - BYOK mode requires an explicit composite FK reference to an active,
      validated `organization_ai_provider_keys` record owned by the SAME
      organization and matching the configured provider.
    - Managed mode forbids any `provider_key_id` reference.
    """

    __tablename__ = "chatbot_provider_configs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    chatbot_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, unique=True
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, index=True
    )
    billing_mode: Mapped[str] = mapped_column(String(16), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    model_name: Mapped[str] = mapped_column(String(128), nullable=False)
    provider_key_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True, index=True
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
        ForeignKeyConstraint(
            ["chatbot_id", "organization_id"],
            ["chatbots.id", "chatbots.organization_id"],
            ondelete="CASCADE",
            name="fk_chatbot_provider_cfg_chatbot_org",
        ),
        ForeignKeyConstraint(
            ["provider_key_id", "organization_id", "provider"],
            [
                "organization_ai_provider_keys.id",
                "organization_ai_provider_keys.organization_id",
                "organization_ai_provider_keys.provider",
            ],
            ondelete="RESTRICT",
            name="fk_chatbot_provider_cfg_org_key",
        ),
        CheckConstraint(
            "billing_mode IN ('managed', 'byok')",
            name="ck_chatbot_provider_cfg_billing_mode",
        ),
        CheckConstraint(
            "provider IN ('openai', 'gemini', 'claude', 'groq', 'mock')",
            name="ck_chatbot_provider_cfg_provider",
        ),
        CheckConstraint(
            "length(trim(model_name)) > 0",
            name="ck_chatbot_provider_cfg_model_non_empty",
        ),
        CheckConstraint(
            "(billing_mode = 'byok' AND provider_key_id IS NOT NULL "
            "AND provider IN ('openai', 'gemini', 'claude')) "
            "OR (billing_mode = 'managed' AND provider_key_id IS NULL)",
            name="ck_chatbot_provider_cfg_mode_key_pairing",
        ),
    )


class SessionAllowance(Base):
    """Included monthly visitor-session allowance (separate from Aptlyst Credits)."""

    __tablename__ = "session_allowances"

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
    granted_sessions: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    consumed_sessions: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="active", server_default="active"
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

    @property
    def remaining_sessions(self) -> int:
        return self.granted_sessions - self.consumed_sessions

    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "billing_period_id",
            name="uq_session_allowances_org_period",
        ),
        UniqueConstraint(
            "id",
            "organization_id",
            "billing_period_id",
            name="uq_session_allowances_identity",
        ),
        CheckConstraint(
            "status IN ('active', 'expired')",
            name="ck_session_allowances_status",
        ),
        CheckConstraint(
            "granted_sessions >= 0 AND consumed_sessions >= 0",
            name="ck_session_allowances_non_negative",
        ),
        CheckConstraint(
            "consumed_sessions <= granted_sessions",
            name="ck_session_allowances_balance",
        ),
    )


class PrepaidSessionPack(Base):
    """Purchased prepaid session pack (separate from Aptlyst Credits).

    Unused balances are preserved when a subscription becomes inactive and
    are never automatically expired on subscription inactivity.
    """

    __tablename__ = "prepaid_session_packs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    purchase_reference: Mapped[str] = mapped_column(String(128), nullable=False)
    granted_sessions: Mapped[int] = mapped_column(BigInteger, nullable=False)
    consumed_sessions: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="active", server_default="active"
    )
    purchased_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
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

    @property
    def remaining_sessions(self) -> int:
        return self.granted_sessions - self.consumed_sessions

    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "purchase_reference",
            name="uq_prepaid_session_packs_org_ref",
        ),
        UniqueConstraint(
            "id",
            "organization_id",
            name="uq_prepaid_session_packs_identity",
        ),
        CheckConstraint(
            "length(trim(purchase_reference)) > 0",
            name="ck_prepaid_session_packs_ref_non_empty",
        ),
        CheckConstraint(
            "status IN ('active', 'exhausted', 'voided')",
            name="ck_prepaid_session_packs_status",
        ),
        CheckConstraint(
            "granted_sessions > 0 AND consumed_sessions >= 0",
            name="ck_prepaid_session_packs_non_negative",
        ),
        CheckConstraint(
            "consumed_sessions <= granted_sessions",
            name="ck_prepaid_session_packs_balance",
        ),
        Index(
            "ix_prepaid_session_packs_fifo",
            "organization_id",
            "status",
            "purchased_at",
            "id",
        ),
    )


class ConversationSession(Base):
    """Billable visitor session (started only on first visitor message, never widget open).

    - Inactivity window: 30 minutes (enforced by runtime when writing activity/expiry).
    - Partial unique index guarantees at most one active session per conversation while
      retaining full historical expired session rows for auditability.
    """

    __tablename__ = "conversation_sessions"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, index=True
    )
    chatbot_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, index=True
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, index=True
    )
    billing_period_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organization_billing_periods.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="active", server_default="active"
    )
    allowance_source: Mapped[str] = mapped_column(String(24), nullable=False)
    session_allowance_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    prepaid_pack_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    last_visitor_activity_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    released_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    release_reason: Mapped[str | None] = mapped_column(String(128), nullable=True)
    release_idempotency_key: Mapped[str | None] = mapped_column(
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
        ForeignKeyConstraint(
            ["conversation_id", "organization_id", "chatbot_id"],
            [
                "conversations.id",
                "conversations.organization_id",
                "conversations.chatbot_id",
            ],
            ondelete="CASCADE",
            name="fk_conv_sessions_conversation_identity",
        ),
        ForeignKeyConstraint(
            ["session_allowance_id", "organization_id", "billing_period_id"],
            [
                "session_allowances.id",
                "session_allowances.organization_id",
                "session_allowances.billing_period_id",
            ],
            ondelete="RESTRICT",
            name="fk_conv_sessions_allowance_identity",
        ),
        ForeignKeyConstraint(
            ["prepaid_pack_id", "organization_id"],
            [
                "prepaid_session_packs.id",
                "prepaid_session_packs.organization_id",
            ],
            ondelete="RESTRICT",
            name="fk_conv_sessions_prepaid_pack_identity",
        ),
        UniqueConstraint(
            "organization_id",
            "idempotency_key",
            name="uq_conv_sessions_org_idempotency",
        ),
        CheckConstraint(
            "status IN ('active', 'expired', 'released')",
            name="ck_conv_sessions_status",
        ),
        CheckConstraint(
            "allowance_source IN ('included_monthly', 'prepaid_pack')",
            name="ck_conv_sessions_allowance_source",
        ),
        CheckConstraint(
            "(allowance_source = 'included_monthly' AND session_allowance_id IS NOT NULL "
            "AND prepaid_pack_id IS NULL) "
            "OR (allowance_source = 'prepaid_pack' AND prepaid_pack_id IS NOT NULL "
            "AND session_allowance_id IS NULL)",
            name="ck_conv_sessions_source_fk_pairing",
        ),
        CheckConstraint(
            "expires_at = last_visitor_activity_at + interval '30 minutes'",
            name="ck_conv_sessions_window",
        ),
        CheckConstraint(
            "length(trim(idempotency_key)) > 0",
            name="ck_conv_sessions_idempotency_non_empty",
        ),
        Index(
            "uq_conversation_sessions_single_active",
            "conversation_id",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
        Index(
            "ix_conv_sessions_org_period_status",
            "organization_id",
            "billing_period_id",
            "status",
        ),
    )
