"""Conversation context builder enforcing strict tenant isolation and input bounding."""

import logging
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.chatbot import Chatbot
from app.models.conversation import Message, MessageSenderType
from app.services.llm.base import LLMMessage

logger = logging.getLogger(__name__)

# Conservative byte-level BPE upper bound constants:
# Every byte-level BPE token (including GPT-OSS / o200k / Llama-3) is formed from
# UTF-8 bytes, so len(text.encode("utf-8")) is a strict upper bound on token count
# for any Unicode string. Per-message and base priming overheads account for
# role markers and chat-completions framing tokens.
PROMPT_PRIMING_TOKENS: int = 4
MESSAGE_OVERHEAD_TOKENS: int = 8
# Safety margin reserved below the pricing ceiling to absorb undisclosed
# provider-side chat-template / Harmony envelope / system-preamble tokens.
# Note: This is a conservative engineering margin, not a mathematical guarantee
# of Groq's internal server-side prompt_tokens calculation.
PROVIDER_OVERHEAD_SAFETY_MARGIN_TOKENS: int = 256


class ContextBudgetExceededError(ValueError):
    """Raised when system instructions and current visitor message exceed the safe input budget."""


def estimate_conservative_tokens(text: str) -> int:
    """Return a strict upper-bound token estimate for text using UTF-8 byte length."""
    if not text:
        return 0
    return len(text.encode("utf-8"))


def estimate_prompt_tokens(
    messages: list[LLMMessage],
    system_prompt: str | None = None,
) -> int:
    """Estimate total conservative input tokens for messages + optional system prompt."""
    total = PROMPT_PRIMING_TOKENS
    if system_prompt:
        total += MESSAGE_OVERHEAD_TOKENS + estimate_conservative_tokens(system_prompt)
    for msg in messages:
        total += MESSAGE_OVERHEAD_TOKENS + estimate_conservative_tokens(msg.content)
    return total


def compute_effective_input_budget(
    max_input_tokens: int,
    safety_margin_tokens: int = PROVIDER_OVERHEAD_SAFETY_MARGIN_TOKENS,
) -> int:
    """Return the usable application input-token budget below the pricing reservation ceiling."""
    if safety_margin_tokens < 0:
        raise ValueError("safety_margin_tokens must be non-negative")
    effective = max_input_tokens - safety_margin_tokens
    min_required = PROMPT_PRIMING_TOKENS + MESSAGE_OVERHEAD_TOKENS + 1
    if effective < min_required:
        raise ValueError(
            f"Effective input budget ({effective}) after safety margin ({safety_margin_tokens}) "
            f"is too small for minimum prompt framing ({min_required})"
        )
    return effective


def validate_minimum_input_budget(
    *,
    system_prompt: str | None,
    current_message_content: str,
    max_input_tokens: int,
    safety_margin_tokens: int = PROVIDER_OVERHEAD_SAFETY_MARGIN_TOKENS,
) -> None:
    """Fail closed if system_prompt + current_message_content cannot fit within the safe budget."""
    effective_budget = compute_effective_input_budget(
        max_input_tokens, safety_margin_tokens=safety_margin_tokens
    )
    available = effective_budget - PROMPT_PRIMING_TOKENS
    sys_cost = (
        (MESSAGE_OVERHEAD_TOKENS + estimate_conservative_tokens(system_prompt))
        if system_prompt
        else 0
    )
    current_cost = MESSAGE_OVERHEAD_TOKENS + estimate_conservative_tokens(current_message_content)
    if sys_cost + current_cost > available:
        raise ContextBudgetExceededError(
            "Request exceeds the supported input context budget even without conversation history."
        )


def apply_input_token_budget(
    *,
    messages: list[LLMMessage],
    system_prompt: str | None,
    max_input_tokens: int,
    safety_margin_tokens: int = 0,
) -> tuple[list[LLMMessage], str | None]:
    """Deterministically bound messages and system_prompt to <= effective input budget.

    Policy:
    1. Reserves safety_margin_tokens (when provided) and PROMPT_PRIMING_TOKENS.
    2. Never silently truncates the current (latest) visitor message. If
       system_prompt + current_msg exceed the available budget, raises
       ContextBudgetExceededError so the caller fails closed before dispatch.
    3. Packs older history turns newest-to-oldest into the remaining budget,
       stopping at the first turn that would exceed the budget so the kept suffix
       remains contiguous and chronological.
    """
    effective_budget = compute_effective_input_budget(
        max_input_tokens, safety_margin_tokens=safety_margin_tokens
    )
    available = effective_budget - PROMPT_PRIMING_TOKENS

    if not messages:
        sys_cost = (
            (MESSAGE_OVERHEAD_TOKENS + estimate_conservative_tokens(system_prompt))
            if system_prompt
            else 0
        )
        if sys_cost > available:
            raise ContextBudgetExceededError(
                "System prompt exceeds the supported input context budget."
            )
        return [], system_prompt

    history = messages[:-1]
    current_msg = messages[-1]

    current_cost = MESSAGE_OVERHEAD_TOKENS + estimate_conservative_tokens(current_msg.content)
    sys_cost = (
        (MESSAGE_OVERHEAD_TOKENS + estimate_conservative_tokens(system_prompt))
        if system_prompt
        else 0
    )

    if sys_cost + current_cost > available:
        raise ContextBudgetExceededError(
            "Request exceeds the supported input context budget even without conversation history."
        )

    remaining = available - (sys_cost + current_cost)

    kept_history_reversed: list[LLMMessage] = []
    for msg in reversed(history):
        msg_cost = MESSAGE_OVERHEAD_TOKENS + estimate_conservative_tokens(msg.content)
        if msg_cost <= remaining:
            kept_history_reversed.append(msg)
            remaining -= msg_cost
        else:
            break

    kept_history = list(reversed(kept_history_reversed))
    return [*kept_history, current_msg], system_prompt


async def build_conversation_context(
    db: AsyncSession,
    chatbot: Chatbot,
    conversation_id: uuid.UUID,
    current_message: Message,
    max_context_messages: int = 10,
    max_input_tokens: int | None = None,
) -> list[LLMMessage]:
    """Assemble chronological conversation history for LLM prompt context.

    Security & Isolation Guarantees:
    1. Tenant Isolation: Messages are queried exclusively by conversation_id.
       Cross-conversation or cross-tenant messages are never included.
    2. Role Separation: Chatbot instructions are retained exclusively as system
       instructions. Visitor messages are strictly assigned role='user'.
    3. Input Bounding: History is bounded to max_context_messages turns.
    4. Current Message: The current visitor message is always included as the final turn.

    Args:
        db: Active AsyncSession.
        chatbot: Authenticated Chatbot model instance.
        conversation_id: UUID of the persistent conversation.
        current_message: The newly persisted visitor Message record.
        max_context_messages: Maximum total messages to include in the prompt context.

    Returns:
        list[LLMMessage]: Chronological context turns ready for provider consumption.
    """
    # Reserve 1 slot for current message
    history_limit = max(0, max_context_messages - 1)

    history_messages: list[Message] = []
    if history_limit > 0:
        # Fetch the most recent messages preceding current_message within this conversation
        stmt = (
            select(Message)
            .where(
                Message.conversation_id == conversation_id,
                Message.id != current_message.id,
            )
            .order_by(Message.created_at.desc())
            .limit(history_limit)
        )
        result = await db.execute(stmt)
        # Reverse to restore chronological order (oldest -> newest)
        history_messages = list(reversed(result.scalars().all()))

    context: list[LLMMessage] = []

    # Map previous history turns
    for msg in history_messages:
        if msg.sender_type == MessageSenderType.visitor:
            role = "user"
        elif msg.sender_type == MessageSenderType.assistant:
            role = "assistant"
        elif msg.sender_type == MessageSenderType.system:
            role = "system"
        else:
            continue

        context.append(LLMMessage(role=role, content=msg.content))

    # Append current visitor message as the latest turn
    context.append(LLMMessage(role="user", content=current_message.content))

    if max_input_tokens is not None:
        context, _ = apply_input_token_budget(
            messages=context,
            system_prompt=chatbot.instructions,
            max_input_tokens=max_input_tokens,
        )

    return context
