"""Add cached_prompt_tokens to llm_usage_logs and generation_task_attempts.

Revision ID: b5c6d7e8f9a4
Revises: a4b5c6d7e8f3
Create Date: 2026-12-02 15:30:00.000000+00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "b5c6d7e8f9a4"
down_revision: Union[str, None] = "a4b5c6d7e8f3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "llm_usage_logs",
        sa.Column("cached_prompt_tokens", sa.Integer(), nullable=False, server_default="0"),
    )
    op.drop_constraint("ck_usage_logs_non_negative", "llm_usage_logs", type_="check")
    op.create_check_constraint(
        "ck_usage_logs_non_negative",
        "llm_usage_logs",
        "prompt_tokens >= 0 AND completion_tokens >= 0 AND total_tokens >= 0 "
        "AND cost_micros >= 0 AND latency_ms >= 0 "
        "AND cached_prompt_tokens >= 0 AND cached_prompt_tokens <= prompt_tokens",
    )

    op.add_column(
        "generation_task_attempts",
        sa.Column("cached_prompt_tokens", sa.Integer(), nullable=True),
    )
    op.drop_constraint("ck_attempt_tokens_cost", "generation_task_attempts", type_="check")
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


def downgrade() -> None:
    op.drop_constraint("ck_attempt_tokens_cost", "generation_task_attempts", type_="check")
    op.drop_column("generation_task_attempts", "cached_prompt_tokens")
    op.create_check_constraint(
        "ck_attempt_tokens_cost",
        "generation_task_attempts",
        "(prompt_tokens IS NULL OR prompt_tokens >= 0) AND "
        "(completion_tokens IS NULL OR completion_tokens >= 0) AND "
        "(cost_micros IS NULL OR cost_micros >= 0) AND "
        "(latency_ms IS NULL OR latency_ms >= 0)",
    )

    op.drop_constraint("ck_usage_logs_non_negative", "llm_usage_logs", type_="check")
    op.drop_column("llm_usage_logs", "cached_prompt_tokens")
    op.create_check_constraint(
        "ck_usage_logs_non_negative",
        "llm_usage_logs",
        "prompt_tokens >= 0 AND completion_tokens >= 0 AND total_tokens >= 0 "
        "AND cost_micros >= 0 AND latency_ms >= 0",
    )
