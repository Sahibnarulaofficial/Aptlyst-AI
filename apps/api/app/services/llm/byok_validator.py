"""Pluggable BYOK provider credential validator contract.

Live provider validation requests are NOT implemented in Stage 3B.3-C-C;
the default validator fails closed with `VALIDATOR_NOT_CONFIGURED`.
"""

from __future__ import annotations

import enum
from abc import ABC, abstractmethod
from dataclasses import dataclass

from pydantic import SecretStr


class BYOKValidationStatus(str, enum.Enum):
    """Sanitized outcome category for BYOK credential validation."""

    VALID = "valid"
    INVALID = "invalid"
    RATE_LIMITED = "rate_limited"
    TIMEOUT = "timeout"
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    VALIDATOR_NOT_CONFIGURED = "validator_not_configured"


@dataclass(frozen=True)
class BYOKValidationResult:
    """Sanitized validation result (never carries plaintext secrets or raw bodies)."""

    status: BYOKValidationStatus
    message: str

    @property
    def is_valid(self) -> bool:
        return self.status == BYOKValidationStatus.VALID


class BYOKKeyValidator(ABC):
    """Abstract validator verifying a BYOK API key against its target provider."""

    @abstractmethod
    async def validate_key(
        self,
        *,
        provider: str,
        api_key: SecretStr,
    ) -> BYOKValidationResult:
        """Validate `api_key` for `provider` without persisting it."""


class UnconfiguredBYOKKeyValidator(BYOKKeyValidator):
    """Fail-closed default validator used until provider adapters are implemented."""

    async def validate_key(
        self,
        *,
        provider: str,
        api_key: SecretStr,
    ) -> BYOKValidationResult:
        return BYOKValidationResult(
            status=BYOKValidationStatus.VALIDATOR_NOT_CONFIGURED,
            message=f"Live validation for provider '{provider}' is not yet configured.",
        )


def get_byok_key_validator() -> BYOKKeyValidator:
    """Dependency returning the active BYOK key validator (fail-closed by default)."""
    return UnconfiguredBYOKKeyValidator()
