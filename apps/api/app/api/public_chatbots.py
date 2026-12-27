"""Public chatbots API router for unauthenticated widget and embed runtimes."""

import contextlib
import logging
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.visitor_session import (
    VisitorSession,
    create_visitor_token,
    get_verified_visitor_session,
)
from app.config import settings
from app.db.session import get_db
from app.models.chatbot import Chatbot, ChatbotStatus
from app.models.conversation import (
    Conversation,
    ConversationStatus,
    Message,
    MessageSenderType,
)
from app.schemas.chatbot import PublicChatbotConfig
from app.schemas.conversation import (
    ConversationCreate,
    ConversationPublicOut,
    GenerationStatus,
    MessageOut,
    VisitorMessageCreate,
    VisitorMessageResponse,
)
from app.security.rate_limiter import check_rate_limit, get_client_ip
from app.services.billing.session_accounting import (
    SessionAccountingError,
    SessionAllowanceExhaustedError,
    SessionConcurrencyConflictError,
    SessionIdempotencyConflictError,
    SessionSubscriptionIneligibleError,
    SessionTenantError,
    record_visitor_message_session,
    release_session_on_pre_dispatch_failure,
)
from app.services.llm import (
    OrchestrationResult,
    OrchestratorErrorCode,
    orchestrate_assistant_reply,
)
from app.services.llm.streaming_orchestrator import (
    SSE_HEADERS,
    format_sse_event,
    stream_assistant_reply,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/public/chatbots", tags=["public-chatbots"])

DbSession = Annotated[AsyncSession, Depends(get_db)]

MAX_VISITOR_PAYLOAD_BYTES = 16 * 1024  # 16 KB


async def _check_visitor_payload_size(request: Request) -> None:
    """Enforce request body size limit for public visitor endpoints (<= 16 KB)."""
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > MAX_VISITOR_PAYLOAD_BYTES:
                raise HTTPException(
                    status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                    detail="Payload exceeds maximum allowed size of 16 KB",
                )
        except ValueError:
            pass

    body_bytes = await request.body()
    if len(body_bytes) > MAX_VISITOR_PAYLOAD_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="Payload exceeds maximum allowed size of 16 KB",
        )


def _map_orchestrator_error_to_public_message(result: OrchestrationResult) -> str:
    """Translate internal orchestrator error codes into safe, deliberate public error strings.

    Ensures that internal financial details, quota counts, spending limits,
    database IDs, and sensitive infrastructure errors are NEVER exposed to public clients.
    """
    if result.error_code in (
        OrchestratorErrorCode.QUOTA_EXHAUSTED,
        OrchestratorErrorCode.SPENDING_CAP_EXHAUSTED,
    ):
        return "The AI assistant is currently unavailable due to usage limits. Your message was saved."

    if result.error_code in (
        OrchestratorErrorCode.NO_ACTIVE_BILLING_PERIOD,
        OrchestratorErrorCode.SUBSCRIPTION_INACTIVE,
        OrchestratorErrorCode.GRACE_PERIOD_EXPIRED,
        OrchestratorErrorCode.SUBSCRIPTION_NOT_FOUND,
        OrchestratorErrorCode.PROVIDER_ENTITLEMENT_BLOCKED,
        OrchestratorErrorCode.BYOK_NOT_CONFIGURED,
        OrchestratorErrorCode.TRIAL_EXPIRED,
        OrchestratorErrorCode.TRIAL_CREDITS_EXHAUSTED,
        OrchestratorErrorCode.MANAGED_GEMINI_NOT_CONFIGURED,
        OrchestratorErrorCode.MANAGED_CREDITS_EXHAUSTED,
        OrchestratorErrorCode.SESSION_LIMIT_REACHED,
    ):
        return "The AI assistant is currently unavailable due to organization service limits. Your message was saved."

    if result.error_code in (
        OrchestratorErrorCode.PROVIDER_TIMEOUT,
        OrchestratorErrorCode.TASK_QUARANTINED,
    ):
        return "The AI assistant timed out while generating a response. Your message was saved."

    if result.error_code == OrchestratorErrorCode.CONTEXT_BUDGET_EXCEEDED:
        return (
            "Your message could not be processed because the request exceeds the "
            "supported context size. Please shorten your message and try again. "
            "Your message was saved."
        )

    # General provider error, lease fencing, settlement failures, pre-dispatch failures, etc.
    return "The AI assistant is temporarily unavailable. Your message was saved."


_DEFINITE_PRE_DISPATCH_ERROR_CODES: frozenset[OrchestratorErrorCode] = frozenset(
    {
        OrchestratorErrorCode.PROVIDER_ENTITLEMENT_BLOCKED,
        OrchestratorErrorCode.BYOK_NOT_CONFIGURED,
        OrchestratorErrorCode.TRIAL_EXPIRED,
        OrchestratorErrorCode.TRIAL_CREDITS_EXHAUSTED,
        OrchestratorErrorCode.QUOTA_EXHAUSTED,
    }
)


async def _execute_orchestrated_generation(
    db: AsyncSession,
    chatbot: Chatbot,
    conversation_id: uuid.UUID,
    visitor_message: Message,
    consumed_session_id: uuid.UUID | None = None,
) -> VisitorMessageResponse:
    """Coordinate generation turn using the durable billing-aware orchestrator.

    Preserves public response schema:
    - If provider is disabled -> generation_status='skipped'
    - If generation succeeds -> generation_status='completed', assistant_reply and assistant_message populated
    - If generation fails (quota, timeout, provider error, settlement) -> generation_status='failed',
      assistant_reply=None, assistant_message=None, generation_error mapped to safe public text.
      The visitor message remains persisted and intact.
    - Stage F.6.3.1: releases a newly consumed session ONLY on definite pre-dispatch rejection.
    """
    if settings.llm_provider.strip().lower() == "disabled":
        if consumed_session_id is not None:
            try:
                await release_session_on_pre_dispatch_failure(
                    db=db,
                    session_id=consumed_session_id,
                    expected_tenant_org_id=chatbot.organization_id,
                    release_idempotency_key=f"release:{visitor_message.id}",
                    processing_started=False,
                    definite_pre_dispatch_rejection=True,
                    provider_mode="disabled",
                    reason="provider_disabled_pre_dispatch",
                )
                await db.commit()
            except Exception:
                await db.rollback()
        return VisitorMessageResponse(
            message=MessageOut.model_validate(visitor_message),
            assistant_reply=None,
            assistant_message=None,
            generation_status=GenerationStatus.skipped,
            generation_error=None,
        )

    is_prod_env = (getattr(settings, "environment", "") or "").strip().lower() == "production"
    managed_runtime_on = getattr(settings, "managed_gemini_runtime_enabled", False) is True
    is_live_mode = (
        is_prod_env
        or managed_runtime_on
        or settings.llm_provider.strip().lower() not in ("mock", "disabled")
    )
    try:
        orch_result = await orchestrate_assistant_reply(
            db=db,
            chatbot=chatbot,
            conversation_id=conversation_id,
            visitor_message=visitor_message,
            expected_tenant_org_id=chatbot.organization_id if is_live_mode else None,
        )
    except Exception as exc:
        logger.exception(
            "Unexpected error during orchestrated AI generation for conversation %s, visitor message %s: %s",
            conversation_id,
            visitor_message.id,
            exc,
        )
        return VisitorMessageResponse(
            message=MessageOut.model_validate(visitor_message),
            assistant_reply=None,
            assistant_message=None,
            generation_status=GenerationStatus.failed,
            generation_error="The AI assistant is temporarily unavailable. Your message was saved.",
        )

    if orch_result.status == GenerationStatus.completed and orch_result.reply_message:
        return VisitorMessageResponse(
            message=MessageOut.model_validate(visitor_message),
            assistant_reply=orch_result.reply_message.content,
            assistant_message=MessageOut.model_validate(orch_result.reply_message),
            generation_status=GenerationStatus.completed,
            generation_error=None,
        )

    if orch_result.status == GenerationStatus.skipped:
        return VisitorMessageResponse(
            message=MessageOut.model_validate(visitor_message),
            assistant_reply=None,
            assistant_message=None,
            generation_status=GenerationStatus.skipped,
            generation_error=None,
        )

    # Generation failed or quarantined — release newly consumed session ONLY on definite pre-dispatch rejection
    if (
        consumed_session_id is not None
        and orch_result.error_code in _DEFINITE_PRE_DISPATCH_ERROR_CODES
    ):
        try:
            await release_session_on_pre_dispatch_failure(
                db=db,
                session_id=consumed_session_id,
                expected_tenant_org_id=chatbot.organization_id,
                release_idempotency_key=f"release:{visitor_message.id}",
                processing_started=False,
                definite_pre_dispatch_rejection=True,
                provider_mode=settings.llm_provider.strip().lower(),
                reason=orch_result.error_code.value,
            )
            await db.commit()
        except Exception:
            await db.rollback()
    public_error = _map_orchestrator_error_to_public_message(orch_result)
    return VisitorMessageResponse(
        message=MessageOut.model_validate(visitor_message),
        assistant_reply=None,
        assistant_message=None,
        generation_status=GenerationStatus.failed,
        generation_error=public_error,
    )


@router.get("/{bot_id}", response_model=PublicChatbotConfig)
async def get_public_chatbot(
    bot_id: uuid.UUID,
    request: Request,
    db: DbSession,
) -> PublicChatbotConfig:
    """Retrieve public configuration for an active chatbot.

    Unauthenticated endpoint intended for the embeddable website widget.
    Returns 404 if the chatbot does not exist, is in draft mode, or is inactive.
    Never exposes internal instructions, organization IDs, or operational metrics.
    Enforces IP-based rate limiting (60 req/min).
    """
    client_ip = get_client_ip(request)
    await check_rate_limit(
        key=f"pub_cfg:{client_ip}",
        limit=settings.rate_limit_public_config_per_minute,
        window_seconds=60,
        limit_name="public_config",
        request=request,
    )

    result = await db.execute(
        select(Chatbot).where(
            Chatbot.id == bot_id,
            Chatbot.status == ChatbotStatus.active,
        )
    )
    bot = result.scalar_one_or_none()

    if not bot:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Chatbot not found",
        )

    return PublicChatbotConfig.model_validate(bot)


@router.post(
    "/{bot_id}/conversations",
    response_model=ConversationPublicOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_visitor_conversation(
    bot_id: uuid.UUID,
    request: Request,
    db: DbSession,
    body: ConversationCreate | None = None,
) -> ConversationPublicOut:
    """Initialize a persistent conversation for an anonymous visitor.

    Requires an active chatbot. Returns 404 if the chatbot does not exist,
    is in draft mode, or is inactive.
    Issues a cryptographically signed HMAC-SHA256 session token granting
    access only to this conversation and chatbot.
    Enforces dual-window IP rate limiting (10/min, 50/hour) scoped by chatbot.
    """
    await _check_visitor_payload_size(request)

    client_ip = get_client_ip(request)
    # Minute limit: 10/min per IP per chatbot
    await check_rate_limit(
        key=f"conv_create_min:{bot_id}:{client_ip}",
        limit=settings.rate_limit_conversation_create_per_minute,
        window_seconds=60,
        limit_name="conversation_create_minute",
        request=request,
    )
    # Hourly limit: 50/hr per IP per chatbot
    await check_rate_limit(
        key=f"conv_create_hr:{bot_id}:{client_ip}",
        limit=settings.rate_limit_conversation_create_per_hour,
        window_seconds=3600,
        limit_name="conversation_create_hour",
        request=request,
    )

    result = await db.execute(
        select(Chatbot).where(
            Chatbot.id == bot_id,
            Chatbot.status == ChatbotStatus.active,
        )
    )
    bot = result.scalar_one_or_none()
    if not bot:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Chatbot not found",
        )

    # Stage F.6.3.2: block NEW visitor conversations during unresolved payment disputes.
    from app.services.billing.refunds_and_disputes import is_organization_dispute_frozen

    if await is_organization_dispute_frozen(db, organization_id=bot.organization_id):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="This assistant is temporarily unavailable.",
        )

    conv_id = uuid.uuid4()
    requested_visitor_id = body.visitor_id if body else None
    token, visitor_id = create_visitor_token(
        bot_id=bot.id,
        conversation_id=conv_id,
        visitor_id=requested_visitor_id,
    )

    conv = Conversation(
        id=conv_id,
        organization_id=bot.organization_id,
        chatbot_id=bot.id,
        visitor_id=visitor_id,
        status=ConversationStatus.active,
    )
    db.add(conv)
    await db.commit()
    await db.refresh(conv)

    return ConversationPublicOut(
        id=conv.id,
        chatbot_id=conv.chatbot_id,
        visitor_id=conv.visitor_id,
        status=conv.status,
        session_token=token,
        created_at=conv.created_at,
    )


@router.post(
    "/{bot_id}/conversations/{conversation_id}/messages",
    response_model=VisitorMessageResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_visitor_message(
    bot_id: uuid.UUID,
    conversation_id: uuid.UUID,
    body: VisitorMessageCreate,
    request: Request,
    response: Response,
    db: DbSession,
    session: Annotated[VisitorSession, Depends(get_verified_visitor_session)],
) -> VisitorMessageResponse:
    """Submit a message to a persistent visitor conversation.

    Security & Validation:
    - Verified visitor session token matching bot_id and conversation_id.
    - Active chatbot check (404 if bot is not active).
    - Payload size limit enforced (<= 16 KB; returns 413 if exceeded).
    - Message content length validated (1-2000 chars; returns 422 if invalid).
    - Idempotency: if client_message_id is supplied and already recorded for
      this conversation, the existing message is returned safely.

    Explicit API Contract:
    AI assistant replies are not generated in Milestone 1. The 'assistant_reply'
    field is always null in this milestone.
    """
    # Enforce request payload size limit (<= 16 KB)
    await _check_visitor_payload_size(request)

    # Rate Limiting:
    # 1. Visitor session rate limit: 20 msg/min
    await check_rate_limit(
        key=f"msg_create_session:{conversation_id}",
        limit=settings.rate_limit_message_create_per_visitor_minute,
        window_seconds=60,
        limit_name="message_create_session",
        request=request,
    )
    # 2. Client IP rate limit: 40 msg/min
    client_ip = get_client_ip(request)
    await check_rate_limit(
        key=f"msg_create_ip:{client_ip}",
        limit=settings.rate_limit_message_create_per_ip_minute,
        window_seconds=60,
        limit_name="message_create_ip",
        request=request,
    )

    # Verify active chatbot
    bot_result = await db.execute(
        select(Chatbot).where(
            Chatbot.id == bot_id,
            Chatbot.status == ChatbotStatus.active,
        )
    )
    bot = bot_result.scalar_one_or_none()
    if not bot:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Chatbot not found",
        )

    # Verify conversation existence, matching bot, and matching organization (defense-in-depth)
    conv_result = await db.execute(
        select(Conversation).where(
            Conversation.id == conversation_id,
            Conversation.chatbot_id == bot_id,
            Conversation.organization_id == bot.organization_id,
        )
    )
    conv = conv_result.scalar_one_or_none()
    if not conv:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Conversation not found",
        )

    if conv.status != ConversationStatus.active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Conversation is no longer active",
        )

    # Idempotency check: if client_message_id is provided, check for existing message
    if body.client_message_id:
        existing_result = await db.execute(
            select(Message).where(
                Message.conversation_id == conversation_id,
                Message.client_message_id == body.client_message_id,
            )
        )
        existing_msg = existing_result.scalar_one_or_none()
        if existing_msg:
            # Idempotent replay: check if assistant reply already exists
            reply_result = await db.execute(
                select(Message).where(
                    Message.conversation_id == conversation_id,
                    Message.client_message_id == f"reply:{existing_msg.id}",
                )
            )
            existing_reply = reply_result.scalar_one_or_none()
            response.status_code = status.HTTP_200_OK

            if existing_reply:
                return VisitorMessageResponse(
                    message=MessageOut.model_validate(existing_msg),
                    assistant_reply=existing_reply.content,
                    assistant_message=MessageOut.model_validate(existing_reply),
                    generation_status=GenerationStatus.completed,
                )

            # Prior generation did not produce a reply; generate if provider is active
            return await _execute_orchestrated_generation(
                db=db,
                chatbot=bot,
                conversation_id=conversation_id,
                visitor_message=existing_msg,
            )

    # Insert visitor message
    msg = Message(
        conversation_id=conversation_id,
        sender_type=MessageSenderType.visitor,
        content=body.content,
        client_message_id=body.client_message_id,
    )
    db.add(msg)
    try:
        await db.commit()
        await db.refresh(msg)
    except IntegrityError:
        await db.rollback()
        # Handle concurrent submission with identical client_message_id
        if body.client_message_id:
            existing_result = await db.execute(
                select(Message).where(
                    Message.conversation_id == conversation_id,
                    Message.client_message_id == body.client_message_id,
                )
            )
            existing_msg = existing_result.scalar_one_or_none()
            if existing_msg:
                response.status_code = status.HTTP_200_OK
                # Check if the concurrent winner already saved an assistant reply
                reply_result = await db.execute(
                    select(Message).where(
                        Message.conversation_id == conversation_id,
                        Message.client_message_id == f"reply:{existing_msg.id}",
                    )
                )
                existing_reply = reply_result.scalar_one_or_none()
                if existing_reply:
                    return VisitorMessageResponse(
                        message=MessageOut.model_validate(existing_msg),
                        assistant_reply=existing_reply.content,
                        assistant_message=MessageOut.model_validate(existing_reply),
                        generation_status=GenerationStatus.completed,
                    )

                return await _execute_orchestrated_generation(
                    db=db,
                    chatbot=bot,
                    conversation_id=conversation_id,
                    visitor_message=existing_msg,
                )
        raise

    # Optional session-accounting gate (Stage F.4.5.1, disabled by default until quotas are approved).
    # Widget opening (`create_visitor_conversation`) NEVER invokes session accounting.
    consumed_session_id: uuid.UUID | None = None
    if getattr(settings, "session_accounting_enabled", False) is True:
        session_idem_key = f"session:{msg.id}"
        try:
            session_result = await record_visitor_message_session(
                db=db,
                conversation_id=conversation_id,
                chatbot_id=bot.id,
                expected_tenant_org_id=bot.organization_id,
                idempotency_key=session_idem_key,
            )
            await db.commit()
            if session_result is not None and session_result.session_consumed:
                consumed_session_id = session_result.session.id
        except SessionTenantError:
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Conversation not found",
            )
        except SessionIdempotencyConflictError:
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Session request conflict",
            )
        except (
            SessionAllowanceExhaustedError,
            SessionSubscriptionIneligibleError,
            SessionConcurrencyConflictError,
            SessionAccountingError,
        ):
            await db.rollback()
            return VisitorMessageResponse(
                message=MessageOut.model_validate(msg),
                assistant_reply=None,
                assistant_message=None,
                generation_status=GenerationStatus.failed,
                generation_error="The AI assistant is currently unavailable due to organization service limits. Your message was saved.",
            )

    # AI Generation Lifecycle (durable, billing-aware orchestrator)
    return await _execute_orchestrated_generation(
        db=db,
        chatbot=bot,
        conversation_id=conversation_id,
        visitor_message=msg,
        consumed_session_id=consumed_session_id,
    )


@router.post("/{bot_id}/conversations/{conversation_id}/messages/stream")
async def stream_visitor_message(
    bot_id: uuid.UUID,
    conversation_id: uuid.UUID,
    body: VisitorMessageCreate,
    request: Request,
    db: DbSession,
    session: Annotated[VisitorSession, Depends(get_verified_visitor_session)],
) -> StreamingResponse:
    """Submit a visitor message and stream the AI reply over Server-Sent Events (SSE).

    Reuses the exact same authentication, rate limiting, payload limits,
    tenant-isolation predicates, message idempotency, and opt-in session
    accounting semantics as ``create_visitor_message``.
    """
    await _check_visitor_payload_size(request)

    await check_rate_limit(
        key=f"msg_create_session:{conversation_id}",
        limit=settings.rate_limit_message_create_per_visitor_minute,
        window_seconds=60,
        limit_name="message_create_session",
        request=request,
    )
    client_ip = get_client_ip(request)
    await check_rate_limit(
        key=f"msg_create_ip:{client_ip}",
        limit=settings.rate_limit_message_create_per_ip_minute,
        window_seconds=60,
        limit_name="message_create_ip",
        request=request,
    )

    bot = (
        await db.execute(
            select(Chatbot).where(
                Chatbot.id == bot_id,
                Chatbot.status == ChatbotStatus.active,
            )
        )
    ).scalar_one_or_none()
    if not bot:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Chatbot not found",
        )

    conv = (
        await db.execute(
            select(Conversation).where(
                Conversation.id == conversation_id,
                Conversation.chatbot_id == bot_id,
                Conversation.organization_id == bot.organization_id,
            )
        )
    ).scalar_one_or_none()
    if not conv:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Conversation not found",
        )

    if conv.status != ConversationStatus.active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Conversation is no longer active",
        )

    # Idempotency check before persisting a new visitor message
    visitor_msg: Message | None = None
    if body.client_message_id:
        visitor_msg = (
            await db.execute(
                select(Message).where(
                    Message.conversation_id == conversation_id,
                    Message.client_message_id == body.client_message_id,
                )
            )
        ).scalar_one_or_none()

    if visitor_msg is None:
        visitor_msg = Message(
            conversation_id=conversation_id,
            sender_type=MessageSenderType.visitor,
            content=body.content,
            client_message_id=body.client_message_id,
        )
        db.add(visitor_msg)
        try:
            await db.commit()
            await db.refresh(visitor_msg)
        except IntegrityError:
            await db.rollback()
            if body.client_message_id:
                visitor_msg = (
                    await db.execute(
                        select(Message).where(
                            Message.conversation_id == conversation_id,
                            Message.client_message_id == body.client_message_id,
                        )
                    )
                ).scalar_one_or_none()
            if visitor_msg is None:
                raise
        else:
            # Session accounting runs only for newly persisted visitor messages when enabled
            consumed_session_id: uuid.UUID | None = None
            if getattr(settings, "session_accounting_enabled", False) is True:
                try:
                    stream_session_result = await record_visitor_message_session(
                        db=db,
                        conversation_id=conversation_id,
                        chatbot_id=bot.id,
                        expected_tenant_org_id=bot.organization_id,
                        idempotency_key=f"session:{visitor_msg.id}",
                    )
                    await db.commit()
                    if stream_session_result is not None and stream_session_result.session_consumed:
                        consumed_session_id = stream_session_result.session.id
                except SessionTenantError:
                    await db.rollback()
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail="Conversation not found",
                    )
                except SessionIdempotencyConflictError:
                    await db.rollback()
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Session request conflict",
                    )
                except (
                    SessionAllowanceExhaustedError,
                    SessionSubscriptionIneligibleError,
                    SessionConcurrencyConflictError,
                    SessionAccountingError,
                ):
                    await db.rollback()
                    async def _session_err_gen():
                        yield format_sse_event(
                            "error",
                            {
                                "generation_status": GenerationStatus.failed.value,
                                "error": "The AI assistant is currently unavailable due to organization service limits. Your message was saved.",
                            },
                        )
                    return StreamingResponse(
                        _session_err_gen(),
                        media_type="text/event-stream",
                        headers=SSE_HEADERS,
                    )

    is_prod_env = (getattr(settings, "environment", "") or "").strip().lower() == "production"
    managed_runtime_on = getattr(settings, "managed_gemini_runtime_enabled", False) is True
    is_live_mode = (
        is_prod_env
        or managed_runtime_on
        or settings.llm_provider.strip().lower() not in ("mock", "disabled")
    )

    _pre_dispatch_code_strs = frozenset(c.value for c in _DEFINITE_PRE_DISPATCH_ERROR_CODES) | {"PROVIDER_DISABLED"}
    _stream_consumed_session_id = locals().get("consumed_session_id")

    async def _event_stream():
        emitted_partial_output = False
        stream_iter = stream_assistant_reply(
            db=db,
            chatbot=bot,
            conversation_id=conversation_id,
            visitor_message=visitor_msg,
            expected_tenant_org_id=bot.organization_id if is_live_mode else None,
        )
        try:
            async with contextlib.aclosing(stream_iter) as stream:
                async for item in stream:
                    ev_name = item.get("event")
                    ev_data = item.get("data") or {}
                    if ev_name in ("token", "delta", "chunk"):
                        emitted_partial_output = True
                    elif (
                        ev_name == "error"
                        and not emitted_partial_output
                        and _stream_consumed_session_id is not None
                        and str(ev_data.get("error_code") or "") in _pre_dispatch_code_strs
                    ):
                        try:
                            await release_session_on_pre_dispatch_failure(
                                db=db,
                                session_id=_stream_consumed_session_id,
                                expected_tenant_org_id=bot.organization_id,
                                release_idempotency_key=f"release:{visitor_msg.id}",
                                processing_started=False,
                                partial_output_delivered=False,
                                definite_pre_dispatch_rejection=True,
                                provider_mode=settings.llm_provider.strip().lower(),
                                reason=str(ev_data.get("error_code")),
                            )
                            await db.commit()
                        except Exception:
                            await db.rollback()
                    yield format_sse_event(ev_name, ev_data)
        except Exception:
            logger.exception(
                "Unexpected error during SSE streaming for conversation %s",
                conversation_id,
            )
            yield format_sse_event(
                "error",
                {
                    "generation_status": GenerationStatus.failed.value,
                    "error": "The AI assistant is temporarily unavailable. Your message was saved.",
                },
            )

    return StreamingResponse(
        _event_stream(),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )


@router.get(
    "/{bot_id}/conversations/{conversation_id}/messages",
    response_model=list[MessageOut],
)
async def list_conversation_messages(
    bot_id: uuid.UUID,
    conversation_id: uuid.UUID,
    request: Request,
    db: DbSession,
    session: Annotated[VisitorSession, Depends(get_verified_visitor_session)],
) -> list[MessageOut]:
    """Retrieve the full chronological message transcript for a visitor conversation.

    Requires a valid signed visitor session token matching bot_id and conversation_id.
    Enforces visitor session (30 req/min) and IP (60 req/min) rate limiting.
    """
    # Rate Limiting:
    # 1. Visitor session rate limit: 30 req/min
    await check_rate_limit(
        key=f"msg_list_session:{conversation_id}",
        limit=settings.rate_limit_messages_list_per_visitor_minute,
        window_seconds=60,
        limit_name="messages_list_session",
        request=request,
    )
    # 2. Client IP rate limit: 60 req/min
    client_ip = get_client_ip(request)
    await check_rate_limit(
        key=f"msg_list_ip:{client_ip}",
        limit=settings.rate_limit_messages_list_per_ip_minute,
        window_seconds=60,
        limit_name="messages_list_ip",
        request=request,
    )

    # Verify active chatbot
    bot_result = await db.execute(
        select(Chatbot).where(
            Chatbot.id == bot_id,
            Chatbot.status == ChatbotStatus.active,
        )
    )
    bot = bot_result.scalar_one_or_none()
    if not bot:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Chatbot not found",
        )

    # Verify conversation exists and matches bot + organization
    conv_result = await db.execute(
        select(Conversation).where(
            Conversation.id == conversation_id,
            Conversation.chatbot_id == bot_id,
            Conversation.organization_id == bot.organization_id,
        )
    )
    if not conv_result.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Conversation not found",
        )

    result = await db.execute(
        select(Message)
        .where(Message.conversation_id == conversation_id)
        .order_by(Message.created_at.asc())
    )
    messages = result.scalars().all()
    return [MessageOut.model_validate(m) for m in messages]
