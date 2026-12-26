"""Append-only BYOK provider usage and billing-attribution model (Stage F.5.5.4E).

Persists customer-billed BYOK usage (`billing_mode='byok'`,
`provider_cost_status='customer_billed_unknown'`) separately from the Aptlyst
Credit ledger so BYOK requests never deduct Aptlyst Credits or fabricate
provider invoice amounts.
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
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

BYOK_USAGE_PROVIDERS: tuple[str, ...] = ("gemini", "openai", "claude")
BYOK_USAGE_DELIVERY_MODES: tuple[str, ...] = ("non_streaming", "streaming")
BYOK_USAGE_OUTCOMES: tuple[str, ...] = (
    "completed",
    "pre_dispatch_failure",
    "provider_failure",
    "partial_stream",
    "timeout_or_cancelled",
    "usage_missing_or_malformed",
    "persistence_failure",
)


class ByokUsageRecord(Base):
    """Append-only record of BYOK provider usage & `customer_billed_unknown` attribution.

    Security & accounting invariants:
    - Never stores API keys, raw credentials, auth headers, prompts, or responses.
    - Nullable token fields remain NULL when unreported or malformed (never zeroed).
    - Composite FK binds `(conversation_id, organization_id, chatbot_id)` to
      `public.conversations`.
    - `UNIQUE (organization_id, request_correlation_id)` guarantees idempotent replay.
    - RLS enabled with zero permissive policies for runtime/public roles.
    - UPDATE and DELETE blocked by `billing_ledger.prevent_append_only_mutation()`.
    """

    __tablename__ = "byok_usage_records"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    chatbot_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    conversation_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    request_correlation_id: Mapped[str] = mapped_column(String(128), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    model_name: Mapped[str] = mapped_column(String(128), nullable=False)
    billing_mode: Mapped[str] = mapped_column(
        String(16), nullable=False, default="byok", server_default="byok"
    )
    provider_cost_status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="customer_billed_unknown",
        server_default="customer_billed_unknown",
    )
    delivery_mode: Mapped[str] = mapped_column(String(16), nullable=False)
    outcome: Mapped[str] = mapped_column(String(40), nullable=False)
    usage_reported: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    input_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    cached_input_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    thinking_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    cache_creation_5m_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    cache_creation_1h_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    provider_error_class: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reconciliation_required: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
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
            name="fk_byok_usage_conversation_identity",
        ),
        UniqueConstraint(
            "organization_id",
            "request_correlation_id",
            name="uq_byok_usage_org_req",
        ),
        CheckConstraint(
            "provider IN ('gemini', 'openai', 'claude')",
            name="ck_byok_usage_provider",
        ),
        CheckConstraint(
            "length(trim(model_name)) > 0",
            name="ck_byok_usage_model_non_empty",
        ),
        CheckConstraint(
            "length(trim(request_correlation_id)) > 0",
            name="ck_byok_usage_req_non_empty",
        ),
        CheckConstraint(
            "billing_mode = 'byok'",
            name="ck_byok_usage_billing_mode",
        ),
        CheckConstraint(
            "provider_cost_status = 'customer_billed_unknown'",
            name="ck_byok_usage_cost_status",
        ),
        CheckConstraint(
            "delivery_mode IN ('non_streaming', 'streaming')",
            name="ck_byok_usage_delivery_mode",
        ),
        CheckConstraint(
            "outcome IN ('completed', 'pre_dispatch_failure', 'provider_failure', "
            "'partial_stream', 'timeout_or_cancelled', 'usage_missing_or_malformed', "
            "'persistence_failure')",
            name="ck_byok_usage_outcome",
        ),
        CheckConstraint(
            "(input_tokens IS NULL OR input_tokens >= 0) AND "
            "(output_tokens IS NULL OR output_tokens >= 0) AND "
            "(cached_input_tokens IS NULL OR cached_input_tokens >= 0) AND "
            "(thinking_tokens IS NULL OR thinking_tokens >= 0) AND "
            "(cache_creation_5m_tokens IS NULL OR cache_creation_5m_tokens >= 0) AND "
            "(cache_creation_1h_tokens IS NULL OR cache_creation_1h_tokens >= 0)",
            name="ck_byok_usage_non_negative_tokens",
        ),
        Index(
            "ix_byok_usage_org_created",
            "organization_id",
            "created_at",
        ),
        Index(
            "ix_byok_usage_org_recon",
            "organization_id",
            "reconciliation_required",
        ),
    )
