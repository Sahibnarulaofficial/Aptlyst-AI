"""Pydantic schemas for organization-level BYOK AI provider settings."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, SecretStr, field_validator

BYOKProviderName = Literal["openai", "gemini", "claude"]


class AIProviderValidateRequest(BaseModel):
    """Secret-safe request payload for validating a proposed BYOK API key."""

    provider: BYOKProviderName
    api_key: SecretStr = Field(min_length=1, max_length=512)

    @field_validator("api_key")
    @classmethod
    def validate_non_blank_api_key(cls, v: SecretStr) -> SecretStr:
        if not v.get_secret_value().strip():
            raise ValueError("API key must not be empty or whitespace")
        return v


class AIProviderUpsertRequest(BaseModel):
    """Secret-safe request payload for saving or replacing a BYOK API key."""

    api_key: SecretStr = Field(min_length=1, max_length=512)

    @field_validator("api_key")
    @classmethod
    def validate_non_blank_api_key(cls, v: SecretStr) -> SecretStr:
        if not v.get_secret_value().strip():
            raise ValueError("API key must not be empty or whitespace")
        return v


class AIProviderMetadataOut(BaseModel):
    """Safe metadata-only representation of an organization's BYOK provider state.

    Never contains plaintext keys, ciphertext, wrapped DEKs, nonces, or key fragments.
    """

    provider: BYOKProviderName
    status: Literal["not_configured", "active", "revoked"]
    is_configured: bool
    last_validated_at: datetime | None = None
    last_used_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    revoked_at: datetime | None = None


class AIProviderValidationOut(BaseModel):
    """Sanitized outcome of a BYOK key validation check."""

    provider: BYOKProviderName
    valid: bool
    status: str
    message: str
