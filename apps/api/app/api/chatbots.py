"""Chatbots API router."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.organizations import _require_org_role
from app.auth.dependencies import AuthenticatedUser
from app.db.session import get_db
from app.models.chatbot import Chatbot
from app.models.conversation import Conversation, Message
from app.models.organization import MemberRole
from app.schemas.chatbot import ChatbotCreate, ChatbotOut, ChatbotUpdate
from app.schemas.conversation import DashboardConversationOut

router = APIRouter(prefix="/organizations/{org_id}/chatbots", tags=["chatbots"])

DbSession = Annotated[AsyncSession, Depends(get_db)]


@router.get("", response_model=list[ChatbotOut])
async def list_chatbots(
    org_id: uuid.UUID,
    current_user: AuthenticatedUser,
    db: DbSession,
) -> list[ChatbotOut]:
    """List all chatbots belonging to the specified organization.

    Requires membership in the organization. Returns 404 for non-members.
    """
    await _require_org_role(org_id, current_user.id, db, minimum_role=MemberRole.member)

    result = await db.execute(
        select(Chatbot)
        .where(Chatbot.organization_id == org_id)
        .order_by(Chatbot.created_at.desc())
    )
    chatbots = result.scalars().all()

    return [
        ChatbotOut(
            id=bot.id,
            organization_id=bot.organization_id,
            name=bot.name,
            description=bot.description,
            website_url=bot.website_url,
            welcome_message=bot.welcome_message,
            instructions=bot.instructions,
            primary_color=bot.primary_color,
            status=bot.status,
            conversations_count=0,
            leads_count=0,
            last_active=bot.created_at,
            created_at=bot.created_at,
            updated_at=bot.updated_at,
        )
        for bot in chatbots
    ]


@router.post("", response_model=ChatbotOut, status_code=status.HTTP_201_CREATED)
async def create_chatbot(
    org_id: uuid.UUID,
    body: ChatbotCreate,
    current_user: AuthenticatedUser,
    db: DbSession,
) -> ChatbotOut:
    """Create a new chatbot scoped to the specified organization.

    Requires member role or higher in the organization. Returns 404 for non-members.
    """
    await _require_org_role(org_id, current_user.id, db, minimum_role=MemberRole.member)

    from app.services.billing.trial_lifecycle import enforce_dashboard_mutation_access

    await enforce_dashboard_mutation_access(db, organization_id=org_id)

    bot = Chatbot(
        organization_id=org_id,
        name=body.name,
        description=body.description,
        website_url=body.website_url,
        welcome_message=body.welcome_message,
        instructions=body.instructions,
        primary_color=body.primary_color,
        status=body.status,
    )
    db.add(bot)
    await db.commit()
    await db.refresh(bot)

    return ChatbotOut(
        id=bot.id,
        organization_id=bot.organization_id,
        name=bot.name,
        description=bot.description,
        website_url=bot.website_url,
        welcome_message=bot.welcome_message,
        instructions=bot.instructions,
        primary_color=bot.primary_color,
        status=bot.status,
        conversations_count=0,
        leads_count=0,
        last_active=bot.created_at,
        created_at=bot.created_at,
        updated_at=bot.updated_at,
    )


@router.get("/{bot_id}", response_model=ChatbotOut)
async def get_chatbot(
    org_id: uuid.UUID,
    bot_id: uuid.UUID,
    current_user: AuthenticatedUser,
    db: DbSession,
) -> ChatbotOut:
    """Get a single chatbot by ID scoped to the specified organization.

    Returns 404 if the user is not a member or if the chatbot does not belong to org_id.
    """
    await _require_org_role(org_id, current_user.id, db, minimum_role=MemberRole.member)

    result = await db.execute(
        select(Chatbot).where(
            Chatbot.id == bot_id,
            Chatbot.organization_id == org_id,
        )
    )
    bot = result.scalar_one_or_none()
    if bot is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")

    return ChatbotOut(
        id=bot.id,
        organization_id=bot.organization_id,
        name=bot.name,
        description=bot.description,
        website_url=bot.website_url,
        welcome_message=bot.welcome_message,
        instructions=bot.instructions,
        primary_color=bot.primary_color,
        status=bot.status,
        conversations_count=0,
        leads_count=0,
        last_active=bot.created_at,
        created_at=bot.created_at,
        updated_at=bot.updated_at,
    )


@router.patch("/{bot_id}", response_model=ChatbotOut)
async def update_chatbot(
    org_id: uuid.UUID,
    bot_id: uuid.UUID,
    body: ChatbotUpdate,
    current_user: AuthenticatedUser,
    db: DbSession,
) -> ChatbotOut:
    """Update a chatbot scoped to the specified organization.

    Requires member role or higher in the organization. Returns 404 if not found or non-member.
    """
    await _require_org_role(org_id, current_user.id, db, minimum_role=MemberRole.member)

    from app.services.billing.trial_lifecycle import enforce_dashboard_mutation_access

    await enforce_dashboard_mutation_access(db, organization_id=org_id)

    update_data = body.model_dump(exclude_unset=True)
    if not update_data:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No fields provided for update",
        )

    result = await db.execute(
        select(Chatbot).where(
            Chatbot.id == bot_id,
            Chatbot.organization_id == org_id,
        )
    )
    bot = result.scalar_one_or_none()
    if bot is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")

    for field, value in update_data.items():
        setattr(bot, field, value)

    await db.commit()
    await db.refresh(bot)

    return ChatbotOut(
        id=bot.id,
        organization_id=bot.organization_id,
        name=bot.name,
        description=bot.description,
        website_url=bot.website_url,
        welcome_message=bot.welcome_message,
        instructions=bot.instructions,
        primary_color=bot.primary_color,
        status=bot.status,
        conversations_count=0,
        leads_count=0,
        last_active=bot.created_at,
        created_at=bot.created_at,
        updated_at=bot.updated_at,
    )


@router.delete("/{bot_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_chatbot(
    org_id: uuid.UUID,
    bot_id: uuid.UUID,
    current_user: AuthenticatedUser,
    db: DbSession,
) -> Response:
    """Delete a chatbot scoped to the specified organization.

    Requires member role or higher in the organization. Returns 404 if not found or non-member.
    """
    await _require_org_role(org_id, current_user.id, db, minimum_role=MemberRole.member)

    from app.services.billing.trial_lifecycle import enforce_dashboard_mutation_access

    await enforce_dashboard_mutation_access(db, organization_id=org_id)

    result = await db.execute(
        select(Chatbot).where(
            Chatbot.id == bot_id,
            Chatbot.organization_id == org_id,
        )
    )
    bot = result.scalar_one_or_none()
    if bot is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")

    await db.delete(bot)
    await db.commit()

    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{bot_id}/conversations", response_model=list[DashboardConversationOut])
async def list_chatbot_conversations(
    org_id: uuid.UUID,
    bot_id: uuid.UUID,
    current_user: AuthenticatedUser,
    db: DbSession,
) -> list[DashboardConversationOut]:
    """List all conversations for a specific chatbot within the organization.

    Requires membership in the organization. Returns 404 for non-members or if the chatbot
    does not belong to the organization.
    """
    await _require_org_role(org_id, current_user.id, db, minimum_role=MemberRole.member)

    # Verify chatbot belongs to this organization
    bot_result = await db.execute(
        select(Chatbot).where(
            Chatbot.id == bot_id,
            Chatbot.organization_id == org_id,
        )
    )
    if not bot_result.scalar_one_or_none():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chatbot not found")

    stmt = (
        select(
            Conversation,
            func.count(Message.id).label("messages_count"),
            func.max(Message.created_at).label("last_message_at"),
        )
        .outerjoin(Message, Message.conversation_id == Conversation.id)
        .where(
            Conversation.chatbot_id == bot_id,
            Conversation.organization_id == org_id,
        )
        .group_by(Conversation.id)
        .order_by(Conversation.created_at.desc())
    )
    rows = (await db.execute(stmt)).all()

    return [
        DashboardConversationOut(
            id=conv.id,
            chatbot_id=conv.chatbot_id,
            visitor_id=conv.visitor_id,
            status=conv.status,
            messages_count=messages_count,
            last_message_at=last_message_at,
            created_at=conv.created_at,
            updated_at=conv.updated_at,
        )
        for conv, messages_count, last_message_at in rows
    ]
