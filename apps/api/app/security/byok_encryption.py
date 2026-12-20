"""Envelope encryption utilities for organization-level BYOK provider credentials.

Security design:
- Uses AES-256-GCM with a fresh cryptographically random 256-bit DEK and 96-bit
  nonce per encrypted credential.
- Binds Additional Authenticated Data (AAD) to `(format_version, organization_id, provider)`
  to prevent ciphertext transplantation across organizations or providers.
- Wraps each DEK with a versioned external KEK via `KeyEncryptionKeyProvider`,
  allowing future migration to AWS KMS / GCP KMS without schema changes.
- Fails closed on missing, malformed, or mismatched KEKs, nonces, or ciphertexts,
  and never exposes plaintext secrets or KEK material in logs, repr(), or errors.
"""

from __future__ import annotations

import base64
import json
import os
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import SecretStr

from app.config import settings

ENVELOPE_FORMAT_VERSION: str = "v1"
DEK_SIZE_BYTES: int = 32
NONCE_SIZE_BYTES: int = 12
KEK_SIZE_BYTES: int = 32
_WRAPPED_DEK_PREFIX: bytes = b"v1:"
ALLOWED_BYOK_PROVIDERS: frozenset[str] = frozenset({"openai", "gemini", "claude"})


class BYOKEncryptionError(Exception):
    """Base exception for BYOK envelope encryption failures (sanitized)."""


class BYOKConfigurationError(BYOKEncryptionError):
    """Raised when KEK configuration or requested KEK version is missing/invalid."""


class BYOKDecryptionError(BYOKEncryptionError):
    """Raised when ciphertext, nonce, wrapped DEK, or AAD verification fails."""


@dataclass(frozen=True)
class EncryptedBYOKPayload:
    """Encrypted BYOK credential envelope persisted in the database."""

    encrypted_secret: bytes
    encrypted_dek: bytes
    nonce: bytes
    kek_version: str

    def __repr__(self) -> str:
        return (
            f"EncryptedBYOKPayload(kek_version={self.kek_version!r}, "
            f"secret_bytes={len(self.encrypted_secret)}, "
            f"dek_bytes={len(self.encrypted_dek)})"
        )


def build_byok_aad(
    organization_id: uuid.UUID,
    provider: str,
    *,
    format_version: str = ENVELOPE_FORMAT_VERSION,
) -> bytes:
    """Build canonical Additional Authenticated Data binding org, provider, and version."""
    if not isinstance(organization_id, uuid.UUID):
        raise BYOKEncryptionError("Invalid organization_id for BYOK AAD binding.")
    if not isinstance(provider, str) or not provider.strip():
        raise BYOKEncryptionError("Invalid provider for BYOK AAD binding.")
    norm_provider = provider.strip().lower()
    if norm_provider not in ALLOWED_BYOK_PROVIDERS:
        raise BYOKEncryptionError(f"Unsupported BYOK provider '{norm_provider}'.")
    if format_version != ENVELOPE_FORMAT_VERSION:
        raise BYOKEncryptionError(f"Unsupported BYOK envelope format '{format_version}'.")

    return (
        f"aptlyst:byok:{format_version}:org={organization_id}:provider={norm_provider}"
    ).encode("utf-8")


class KeyEncryptionKeyProvider(ABC):
    """Abstract key-encryption boundary (local keyring or future managed KMS)."""

    @property
    @abstractmethod
    def active_kek_version(self) -> str:
        """Return the active KEK version used to wrap newly generated DEKs."""

    @abstractmethod
    def wrap_dek(self, dek: bytes, *, aad: bytes) -> tuple[bytes, str]:
        """Wrap a 32-byte DEK and return `(wrapped_dek_bytes, kek_version)`."""

    @abstractmethod
    def unwrap_dek(self, encrypted_dek: bytes, *, kek_version: str, aad: bytes) -> bytes:
        """Unwrap and authenticate a DEK using the specified `kek_version`."""


class EnvKeyringKEKProvider(KeyEncryptionKeyProvider):
    """Environment-backed versioned KEK keyring using AES-256-GCM key wrapping."""

    def __init__(self, *, active_version: str, keyring: dict[str, bytes]) -> None:
        if not isinstance(active_version, str) or not active_version.strip():
            raise BYOKConfigurationError("Active KEK version must be a non-empty string.")
        norm_active = active_version.strip()
        if not isinstance(keyring, dict) or not keyring:
            raise BYOKConfigurationError("BYOK KEK keyring is empty or not configured.")

        validated: dict[str, bytes] = {}
        for ver, key_bytes in keyring.items():
            if not isinstance(ver, str) or not ver.strip():
                raise BYOKConfigurationError("KEK version identifier must be non-empty.")
            if not isinstance(key_bytes, bytes) or len(key_bytes) != KEK_SIZE_BYTES:
                raise BYOKConfigurationError(
                    f"KEK '{ver}' must be exactly {KEK_SIZE_BYTES} bytes for AES-256-GCM."
                )
            validated[ver.strip()] = key_bytes

        if norm_active not in validated:
            raise BYOKConfigurationError(
                f"Active KEK version '{norm_active}' is not present in the configured keyring."
            )

        self._active_version = norm_active
        self._keyring = validated

    def __repr__(self) -> str:
        return (
            f"EnvKeyringKEKProvider(active_version={self._active_version!r}, "
            f"versions={sorted(self._keyring.keys())!r})"
        )

    @property
    def active_kek_version(self) -> str:
        return self._active_version

    @classmethod
    def from_raw_config(
        cls,
        *,
        active_version: str,
        keyring_json: str | SecretStr,
    ) -> "EnvKeyringKEKProvider":
        raw_json = (
            keyring_json.get_secret_value()
            if isinstance(keyring_json, SecretStr)
            else keyring_json
        )
        if not isinstance(raw_json, str) or not raw_json.strip():
            raise BYOKConfigurationError("BYOK KEK keyring configuration is missing.")
        try:
            parsed = json.loads(raw_json)
        except json.JSONDecodeError as exc:
            raise BYOKConfigurationError("BYOK KEK keyring is not valid JSON.") from exc

        if not isinstance(parsed, dict) or not parsed:
            raise BYOKConfigurationError("BYOK KEK keyring JSON must be a non-empty object.")

        decoded_ring: dict[str, bytes] = {}
        for ver, b64_key in parsed.items():
            if not isinstance(ver, str) or not ver.strip() or not isinstance(b64_key, str):
                raise BYOKConfigurationError("Malformed KEK entry in BYOK keyring.")
            try:
                raw_key = base64.b64decode(b64_key.strip(), validate=True)
            except Exception as exc:
                raise BYOKConfigurationError(
                    f"KEK '{ver}' is not valid base64."
                ) from exc
            if len(raw_key) != KEK_SIZE_BYTES:
                raise BYOKConfigurationError(
                    f"KEK '{ver}' must decode to exactly {KEK_SIZE_BYTES} bytes."
                )
            decoded_ring[ver.strip()] = raw_key

        return cls(active_version=active_version, keyring=decoded_ring)

    @classmethod
    def from_settings(cls) -> "EnvKeyringKEKProvider":
        return cls.from_raw_config(
            active_version=settings.byok_active_kek_version,
            keyring_json=settings.byok_kek_keyring_json,
        )

    def wrap_dek(self, dek: bytes, *, aad: bytes) -> tuple[bytes, str]:
        if not isinstance(dek, bytes) or len(dek) != DEK_SIZE_BYTES:
            raise BYOKEncryptionError("DEK must be 32 bytes.")
        kek = self._keyring[self._active_version]
        wrap_nonce = os.urandom(NONCE_SIZE_BYTES)
        wrapped_ct = AESGCM(kek).encrypt(wrap_nonce, dek, aad)
        return _WRAPPED_DEK_PREFIX + wrap_nonce + wrapped_ct, self._active_version

    def unwrap_dek(self, encrypted_dek: bytes, *, kek_version: str, aad: bytes) -> bytes:
        if not isinstance(kek_version, str) or not kek_version.strip():
            raise BYOKConfigurationError("Missing KEK version for DEK unwrapping.")
        norm_ver = kek_version.strip()
        if norm_ver not in self._keyring:
            raise BYOKConfigurationError(
                f"KEK version '{norm_ver}' is not available in the configured keyring."
            )
        if (
            not isinstance(encrypted_dek, bytes)
            or not encrypted_dek.startswith(_WRAPPED_DEK_PREFIX)
            or len(encrypted_dek) <= len(_WRAPPED_DEK_PREFIX) + NONCE_SIZE_BYTES
        ):
            raise BYOKDecryptionError("Malformed wrapped DEK payload.")

        payload = encrypted_dek[len(_WRAPPED_DEK_PREFIX) :]
        wrap_nonce = payload[:NONCE_SIZE_BYTES]
        wrapped_ct = payload[NONCE_SIZE_BYTES:]
        kek = self._keyring[norm_ver]
        try:
            dek = AESGCM(kek).decrypt(wrap_nonce, wrapped_ct, aad)
        except InvalidTag as exc:
            raise BYOKDecryptionError("Failed to authenticate wrapped DEK.") from exc

        if len(dek) != DEK_SIZE_BYTES:
            raise BYOKDecryptionError("Unwrapped DEK has invalid length.")
        return dek


def encrypt_byok_secret(
    plaintext_secret: str | SecretStr,
    *,
    organization_id: uuid.UUID,
    provider: str,
    kek_provider: KeyEncryptionKeyProvider | None = None,
) -> EncryptedBYOKPayload:
    """Encrypt a plaintext BYOK API key using AES-256-GCM envelope encryption."""
    raw_secret = (
        plaintext_secret.get_secret_value()
        if isinstance(plaintext_secret, SecretStr)
        else plaintext_secret
    )
    if not isinstance(raw_secret, str) or not raw_secret.strip():
        raise BYOKEncryptionError("Plaintext BYOK credential must be a non-empty string.")

    aad = build_byok_aad(organization_id, provider)
    active_kek = kek_provider or EnvKeyringKEKProvider.from_settings()
    dek = os.urandom(DEK_SIZE_BYTES)
    nonce = os.urandom(NONCE_SIZE_BYTES)

    encrypted_secret = AESGCM(dek).encrypt(nonce, raw_secret.encode("utf-8"), aad)
    encrypted_dek, kek_version = active_kek.wrap_dek(dek, aad=aad)

    return EncryptedBYOKPayload(
        encrypted_secret=encrypted_secret,
        encrypted_dek=encrypted_dek,
        nonce=nonce,
        kek_version=kek_version,
    )


def decrypt_byok_secret(
    *,
    encrypted_secret: bytes,
    encrypted_dek: bytes,
    nonce: bytes,
    kek_version: str,
    organization_id: uuid.UUID,
    provider: str,
    kek_provider: KeyEncryptionKeyProvider | None = None,
) -> SecretStr:
    """Decrypt and authenticate a stored BYOK credential into a SecretStr."""
    if not isinstance(nonce, bytes) or len(nonce) != NONCE_SIZE_BYTES:
        raise BYOKDecryptionError("Invalid AES-GCM nonce length.")
    if not isinstance(encrypted_secret, bytes) or len(encrypted_secret) == 0:
        raise BYOKDecryptionError("Encrypted credential payload is empty.")

    aad = build_byok_aad(organization_id, provider)
    active_kek = kek_provider or EnvKeyringKEKProvider.from_settings()
    dek = active_kek.unwrap_dek(encrypted_dek, kek_version=kek_version, aad=aad)

    try:
        plaintext_bytes = AESGCM(dek).decrypt(nonce, encrypted_secret, aad)
    except InvalidTag as exc:
        raise BYOKDecryptionError("Failed to authenticate encrypted BYOK credential.") from exc

    try:
        plaintext = plaintext_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BYOKDecryptionError("Decrypted BYOK credential is not valid UTF-8.") from exc

    if not plaintext.strip():
        raise BYOKDecryptionError("Decrypted BYOK credential is empty.")

    return SecretStr(plaintext)


def rewrap_byok_dek(
    *,
    encrypted_dek: bytes,
    current_kek_version: str,
    organization_id: uuid.UUID,
    provider: str,
    kek_provider: KeyEncryptionKeyProvider | None = None,
) -> tuple[bytes, str]:
    """Re-wrap an existing DEK under the active KEK version without decrypting the secret."""
    aad = build_byok_aad(organization_id, provider)
    active_kek = kek_provider or EnvKeyringKEKProvider.from_settings()
    dek = active_kek.unwrap_dek(encrypted_dek, kek_version=current_kek_version, aad=aad)
    return active_kek.wrap_dek(dek, aad=aad)
