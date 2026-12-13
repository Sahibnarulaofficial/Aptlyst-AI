"""Add organization_ai_provider_keys table with RLS for BYOK credential storage.

Revision ID: c6d7e8f9a0b5
Revises: b5c6d7e8f9a4
Create Date: 2026-12-13 18:35:00.000000+00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "c6d7e8f9a0b5"
down_revision: Union[str, None] = "b5c6d7e8f9a4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "organization_ai_provider_keys",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("encrypted_secret", sa.LargeBinary(), nullable=False),
        sa.Column("encrypted_dek", sa.LargeBinary(), nullable=False),
        sa.Column("nonce", sa.LargeBinary(), nullable=False),
        sa.Column("kek_version", sa.String(length=64), nullable=False),
        sa.Column(
            "status",
            sa.String(length=16),
            nullable=False,
            server_default="active",
        ),
        sa.Column("last_validated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(
            "provider IN ('openai', 'gemini', 'claude')",
            name="ck_org_ai_provider_keys_provider",
        ),
        sa.CheckConstraint(
            "status IN ('active', 'revoked')",
            name="ck_org_ai_provider_keys_status",
        ),
        sa.CheckConstraint(
            "octet_length(nonce) = 12",
            name="ck_org_ai_provider_keys_nonce_len",
        ),
        sa.CheckConstraint(
            "length(trim(kek_version)) > 0",
            name="ck_org_ai_provider_keys_kek_ver",
        ),
        sa.CheckConstraint(
            "(status = 'active' AND revoked_at IS NULL) OR "
            "(status = 'revoked' AND revoked_at IS NOT NULL)",
            name="ck_org_ai_provider_keys_revoked_at",
        ),
    )
    op.create_index(
        "ix_organization_ai_provider_keys_organization_id",
        "organization_ai_provider_keys",
        ["organization_id"],
    )
    op.create_index(
        "uq_org_active_ai_provider_key",
        "organization_ai_provider_keys",
        ["organization_id", "provider"],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )

    # Enable Row-Level Security and revoke direct PostgREST client role privileges
    op.execute("ALTER TABLE organization_ai_provider_keys ENABLE ROW LEVEL SECURITY")
    op.execute(
        "REVOKE ALL ON organization_ai_provider_keys FROM anon, authenticated"
    )


def downgrade() -> None:
    op.execute(
        "GRANT SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER "
        "ON organization_ai_provider_keys TO anon, authenticated"
    )
    op.execute("ALTER TABLE organization_ai_provider_keys DISABLE ROW LEVEL SECURITY")
    op.drop_index(
        "uq_org_active_ai_provider_key",
        table_name="organization_ai_provider_keys",
    )
    op.drop_index(
        "ix_organization_ai_provider_keys_organization_id",
        table_name="organization_ai_provider_keys",
    )
    op.drop_table("organization_ai_provider_keys")
