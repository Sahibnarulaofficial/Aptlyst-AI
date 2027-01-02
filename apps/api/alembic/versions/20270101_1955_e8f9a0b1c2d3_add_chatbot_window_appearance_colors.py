"""Add chat window appearance color columns to chatbots.

Revision ID: e8f9a0b1c2d3
Revises: d7e8f9a0b1c6
Create Date: 2027-01-01 19:55:00.000000
"""

from alembic import op
import sqlalchemy as sa

revision = "e8f9a0b1c2d3"
down_revision = "d7e8f9a0b1c6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "chatbots",
        sa.Column("chat_bg_color", sa.String(length=7), nullable=True, server_default="#F5F7EF"),
    )
    op.add_column(
        "chatbots",
        sa.Column("header_bg_color", sa.String(length=7), nullable=True, server_default="#FFFFFF"),
    )
    op.add_column(
        "chatbots",
        sa.Column("assistant_bubble_color", sa.String(length=7), nullable=True, server_default="#FFFFFF"),
    )
    op.add_column(
        "chatbots",
        sa.Column("assistant_text_color", sa.String(length=7), nullable=True, server_default="#1F261A"),
    )
    op.add_column(
        "chatbots",
        sa.Column("visitor_bubble_color", sa.String(length=7), nullable=True, server_default="#4A543D"),
    )
    op.add_column(
        "chatbots",
        sa.Column("visitor_text_color", sa.String(length=7), nullable=True, server_default="#F5F7EF"),
    )
    op.add_column(
        "chatbots",
        sa.Column("accent_color", sa.String(length=7), nullable=True, server_default="#4A543D"),
    )


def downgrade() -> None:
    op.drop_column("chatbots", "accent_color")
    op.drop_column("chatbots", "visitor_text_color")
    op.drop_column("chatbots", "visitor_bubble_color")
    op.drop_column("chatbots", "assistant_text_color")
    op.drop_column("chatbots", "assistant_bubble_color")
    op.drop_column("chatbots", "header_bg_color")
    op.drop_column("chatbots", "chat_bg_color")
