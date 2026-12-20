"""Organization-scoped BYOK AI provider settings API router."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.organizations import _require_org_role
from app.auth.dependencies import AuthenticatedUser
from app.db.session import get_db
from app.models.ai_provider_key import OrganizationAIProviderKey
from app.models.organization import MemberRole
from app.schemas.ai_providers import (
    AIProviderMetadataOut,
    AIProviderUpsertRequest,
    AIProviderValidateRequest,
    AIProviderValidationOut,
)
from app.security.byok_encryption import (
    ALLOWED_BYOK_PROVIDERS,
    BYOKConfigurationError,
    BYOKEncryptionError,
    encrypt_byok_secret,
)
from app.services.billing.advisory_lock import acquire_advisory_lock
from app.services.llm.byok_validator import (
    BYOKKeyValidator,
    BYOKValidationResult,
    BYOKValidationStatus,
    get_byok_key_validator,
)
from app.services.llm.entitlements import require_paid_byok_management_entitlement

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/organizations/{org_id}/ai-providers",
    tags=["ai-providers"],
)

DbSession = Annotated[AsyncSession, Depends(get_db)]
KeyValidator = Annotated[BYOKKeyValidator, Depends(get_byok_key_validator)]

_SUPPORTED_PROVIDER_ORDER: tuple[str, ...] = ("openai", "gemini", "claude")


def _validate_provider_path(provider: str) -> str:
    norm = (provider or "").strip().lower()
    if norm not in ALLOWED_BYOK_PROVIDERS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unsupported BYOK provider.",
        )
    return norm


def _raise_for_validation_failure(result: BYOKValidationResult) -> None:
    if result.status == BYOKValidationStatus.VALID:
        return
    if result.status == BYOKValidationStatus.INVALID:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid provider API key.",
        )
    if result.status == BYOKValidationStatus.RATE_LIMITED:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Provider rate limit exceeded during key validation. Please retry later.",
        )
    if result.status == BYOKValidationStatus.TIMEOUT:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="Provider validation timed out. Please retry later.",
        )
    if result.status == BYOKValidationStatus.PROVIDER_UNAVAILABLE:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Provider service is temporarily unavailable. Key was not rejected.",
        )
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Provider key validation is currently unavailable.",
    )


def _to_metadata_out(
    provider: str,
    row: OrganizationAIProviderKey | None,
) -> AIProviderMetadataOut:
    if row is None:
        return AIProviderMetadataOut(
            provider=provider,  # type: ignore[arg-type]
            status="not_configured",
            is_configured=False,
        )
    return AIProviderMetadataOut(
        provider=provider,  # type: ignore[arg-type]
        status="active" if row.status == "active" else "revoked",
        is_configured=(row.status == "active"),
        last_validated_at=row.last_validated_at,
        last_used_at=row.last_used_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
        revoked_at=row.revoked_at,
    )


@router.get("", response_model=list[AIProviderMetadataOut])
async def list_ai_providers(
    org_id: uuid.UUID,
    current_user: AuthenticatedUser,
    db: DbSession,
) -> list[AIProviderMetadataOut]:
    """List safe metadata for an organization's BYOK providers (never decrypts)."""
    await _require_org_role(org_id, current_user.id, db, minimum_role=MemberRole.member)

    stmt = (
        select(OrganizationAIProviderKey)
        .where(OrganizationAIProviderKey.organization_id == org_id)
        .order_by(OrganizationAIProviderKey.created_at.desc())
    )
    rows = (await db.execute(stmt)).scalars().all()

    latest_by_provider: dict[str, OrganizationAIProviderKey] = {}
    for row in rows:
        existing = latest_by_provider.get(row.provider)
        if existing is None or (row.status == "active" and existing.status != "active"):
            latest_by_provider[row.provider] = row

    return [
        _to_metadata_out(p, latest_by_provider.get(p))
        for p in _SUPPORTED_PROVIDER_ORDER
    ]


@router.post("/validate", response_model=AIProviderValidationOut)
async def validate_ai_provider_key(
    org_id: uuid.UUID,
    body: AIProviderValidateRequest,
    current_user: AuthenticatedUser,
    db: DbSession,
    validator: KeyValidator,
) -> AIProviderValidationOut:
    """Validate a proposed BYOK credential without persisting it."""
    await _require_org_role(org_id, current_user.id, db, minimum_role=MemberRole.admin)

    entitlement = await require_paid_byok_management_entitlement(
        db,
        organization_id=org_id,
    )
    if not entitlement.is_allowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=entitlement.message or "Organization is not eligible for BYOK management.",
        )

    result = await validator.validate_key(provider=body.provider, api_key=body.api_key)
    _raise_for_validation_failure(result)

    return AIProviderValidationOut(
        provider=body.provider,
        valid=True,
        status=result.status.value,
        message="Provider API key validated.",
    )


@router.put("/{provider}", response_model=AIProviderMetadataOut)
async def upsert_ai_provider_key(
    org_id: uuid.UUID,
    provider: str,
    body: AIProviderUpsertRequest,
    current_user: AuthenticatedUser,
    db: DbSession,
    validator: KeyValidator,
) -> AIProviderMetadataOut:
    """Validate, encrypt, and atomically create or replace an active BYOK credential."""
    norm_provider = _validate_provider_path(provider)
    await _require_org_role(org_id, current_user.id, db, minimum_role=MemberRole.admin)

    entitlement = await require_paid_byok_management_entitlement(
        db,
        organization_id=org_id,
    )
    if not entitlement.is_allowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=entitlement.message or "Organization is not eligible for BYOK management.",
        )

    # Validate outside any database transaction or advisory/row lock
    val_result = await validator.validate_key(provider=norm_provider, api_key=body.api_key)
    _raise_for_validation_failure(val_result)

    try:
        encrypted = encrypt_byok_secret(
            body.api_key,
            organization_id=org_id,
            provider=norm_provider,
        )
    except (BYOKConfigurationError, BYOKEncryptionError):
        logger.error(
            "BYOK encryption failed for org %s provider %s",
            org_id,
            norm_provider,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Credential encryption service is currently unavailable.",
        )

    now = datetime.now(timezone.utc)
    # ADR-005 canonical lock order: Level 0A organization advisory lock FIRST
    await acquire_advisory_lock(db, "organization", org_id)

    stmt_active = (
        select(OrganizationAIProviderKey)
        .where(
            OrganizationAIProviderKey.organization_id == org_id,
            OrganizationAIProviderKey.provider == norm_provider,
            OrganizationAIProviderKey.status == "active",
        )
        .with_for_update()
    )
    prior_active = (await db.execute(stmt_active)).scalar_one_or_none()
    if prior_active is not None:
        prior_active.status = "revoked"
        prior_active.revoked_at = now
        await db.flush()

    new_key = OrganizationAIProviderKey(
        id=uuid.uuid4(),
        organization_id=org_id,
        provider=norm_provider,
        encrypted_secret=encrypted.encrypted_secret,
        encrypted_dek=encrypted.encrypted_dek,
        nonce=encrypted.nonce,
        kek_version=encrypted.kek_version,
        status="active",
        last_validated_at=now,
        created_by_user_id=current_user.id,
        revoked_at=None,
    )
    db.add(new_key)

    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Concurrent credential update conflict. Please retry.",
        )

    await db.refresh(new_key)
    return _to_metadata_out(norm_provider, new_key)


@router.delete("/{provider}", response_model=AIProviderMetadataOut)
async def revoke_ai_provider_key(
    org_id: uuid.UUID,
    provider: str,
    current_user: AuthenticatedUser,
    db: DbSession,
) -> AIProviderMetadataOut:
    """Idempotently revoke an organization's active BYOK credential.

    Intentionally permitted even after subscription expiry or downgrade so
    customers can always revoke stored credentials.
    """
    norm_provider = _validate_provider_path(provider)
    await _require_org_role(org_id, current_user.id, db, minimum_role=MemberRole.admin)

    now = datetime.now(timezone.utc)
    # ADR-005 canonical lock order: Level 0A organization advisory lock FIRST
    await acquire_advisory_lock(db, "organization", org_id)

    stmt_active = (
        select(OrganizationAIProviderKey)
        .where(
            OrganizationAIProviderKey.organization_id == org_id,
            OrganizationAIProviderKey.provider == norm_provider,
            OrganizationAIProviderKey.status == "active",
        )
        .with_for_update()
    )
    active_row = (await db.execute(stmt_active)).scalar_one_or_none()
    if active_row is not None:
        active_row.status = "revoked"
        active_row.revoked_at = now
        await db.commit()
        await db.refresh(active_row)
        return _to_metadata_out(norm_provider, active_row)

    # Check latest historical revoked record for idempotent metadata response
    stmt_latest = (
        select(OrganizationAIProviderKey)
        .where(
            OrganizationAIProviderKey.organization_id == org_id,
            OrganizationAIProviderKey.provider == norm_provider,
        )
        .order_by(OrganizationAIProviderKey.created_at.desc())
        .limit(1)
    )
    latest_row = (await db.execute(stmt_latest)).scalar_one_or_none()
    await db.commit()
    return _to_metadata_out(norm_provider, latest_row)
