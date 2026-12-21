"""Add cache_creation_5m_prompt_tokens and cache_creation_1h_prompt_tokens.

Revision ID: d7e8f9a0b1c6
Revises: c6d7e8f9a0b5
Create Date: 2026-12-21 01:00:00.000000+00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "d7e8f9a0b1c6"
down_revision: Union[str, None] = "c6d7e8f9a0b5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. llm_usage_logs: additive NOT NULL columns defaulting to 0
    op.add_column(
        "llm_usage_logs",
        sa.Column("cache_creation_5m_prompt_tokens", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "llm_usage_logs",
        sa.Column("cache_creation_1h_prompt_tokens", sa.Integer(), nullable=False, server_default="0"),
    )
    op.drop_constraint("ck_usage_logs_non_negative", "llm_usage_logs", type_="check")
    op.create_check_constraint(
        "ck_usage_logs_non_negative",
        "llm_usage_logs",
        "prompt_tokens >= 0 AND completion_tokens >= 0 AND total_tokens >= 0 "
        "AND cost_micros >= 0 AND latency_ms >= 0 "
        "AND cached_prompt_tokens >= 0 "
        "AND cache_creation_5m_prompt_tokens >= 0 "
        "AND cache_creation_1h_prompt_tokens >= 0 "
        "AND (cached_prompt_tokens + cache_creation_5m_prompt_tokens + cache_creation_1h_prompt_tokens) <= prompt_tokens",
    )

    # 2. generation_task_attempts: additive nullable columns
    op.add_column(
        "generation_task_attempts",
        sa.Column("cache_creation_5m_prompt_tokens", sa.Integer(), nullable=True),
    )
    op.add_column(
        "generation_task_attempts",
        sa.Column("cache_creation_1h_prompt_tokens", sa.Integer(), nullable=True),
    )
    op.drop_constraint("ck_attempt_tokens_cost", "generation_task_attempts", type_="check")
    op.create_check_constraint(
        "ck_attempt_tokens_cost",
        "generation_task_attempts",
        "(prompt_tokens IS NULL OR prompt_tokens >= 0) AND "
        "(completion_tokens IS NULL OR completion_tokens >= 0) AND "
        "(cost_micros IS NULL OR cost_micros >= 0) AND "
        "(latency_ms IS NULL OR latency_ms >= 0) AND "
        "(cached_prompt_tokens IS NULL OR (prompt_tokens IS NOT NULL AND cached_prompt_tokens >= 0)) AND "
        "(cache_creation_5m_prompt_tokens IS NULL OR (prompt_tokens IS NOT NULL AND cache_creation_5m_prompt_tokens >= 0)) AND "
        "(cache_creation_1h_prompt_tokens IS NULL OR (prompt_tokens IS NOT NULL AND cache_creation_1h_prompt_tokens >= 0)) AND "
        "(prompt_tokens IS NULL OR ("
        "COALESCE(cached_prompt_tokens, 0) + "
        "COALESCE(cache_creation_5m_prompt_tokens, 0) + "
        "COALESCE(cache_creation_1h_prompt_tokens, 0)"
        ") <= prompt_tokens)",
    )


def downgrade() -> None:
    # Restore Stage 3B.2b constraints and drop additive columns in reverse order
    op.drop_constraint("ck_attempt_tokens_cost", "generation_task_attempts", type_="check")
    op.drop_column("generation_task_attempts", "cache_creation_1h_prompt_tokens")
    op.drop_column("generation_task_attempts", "cache_creation_5m_prompt_tokens")
    op.create_check_constraint(
        "ck_attempt_tokens_cost",
        "generation_task_attempts",
        "(prompt_tokens IS NULL OR prompt_tokens >= 0) AND "
        "(completion_tokens IS NULL OR completion_tokens >= 0) AND "
        "(cost_micros IS NULL OR cost_micros >= 0) AND "
        "(latency_ms IS NULL OR latency_ms >= 0) AND "
        "(cached_prompt_tokens IS NULL OR ("
        "prompt_tokens IS NOT NULL AND cached_prompt_tokens >= 0 "
        "AND cached_prompt_tokens <= prompt_tokens))",
    )

    op.drop_constraint("ck_usage_logs_non_negative", "llm_usage_logs", type_="check")
    op.drop_column("llm_usage_logs", "cache_creation_1h_prompt_tokens")
    op.drop_column("llm_usage_logs", "cache_creation_5m_prompt_tokens")
    op.create_check_constraint(
        "ck_usage_logs_non_negative",
        "llm_usage_logs",
        "prompt_tokens >= 0 AND completion_tokens >= 0 AND total_tokens >= 0 "
        "AND cost_micros >= 0 AND latency_ms >= 0 "
        "AND cached_prompt_tokens >= 0 AND cached_prompt_tokens <= prompt_tokens",
    )
