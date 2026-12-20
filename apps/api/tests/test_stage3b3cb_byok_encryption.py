"""Stage 3B.3-C-B unit tests: AES-256-GCM envelope encryption, KEK rotation, and secret redaction."""

from __future__ import annotations

import base64
import logging
import os
import uuid

import pytest
from pydantic import SecretStr

from app.models.ai_provider_key import OrganizationAIProviderKey
from app.security.byok_encryption import (
    BYOKConfigurationError,
    BYOKDecryptionError,
    BYOKEncryptionError,
    EnvKeyringKEKProvider,
    build_byok_aad,
    decrypt_byok_secret,
    encrypt_byok_secret,
    rewrap_byok_dek,
)


def _b64_key() -> str:
    return base64.b64encode(os.urandom(32)).decode("ascii")


def _make_kek_provider(
    *, active_version: str = "v1", versions: tuple[str, ...] = ("v1",)
) -> tuple[EnvKeyringKEKProvider, dict[str, str]]:
    raw_b64 = {v: _b64_key() for v in versions}
    keyring = {v: base64.b64decode(k) for v, k in raw_b64.items()}
    return EnvKeyringKEKProvider(active_version=active_version, keyring=keyring), raw_b64


def test_envelope_encryption_round_trip_and_randomness() -> None:
    org_id = uuid.uuid4()
    kek_provider, _ = _make_kek_provider()
    sentinel = "sk-sentinel-openai-key-99999"

    p1 = encrypt_byok_secret(
        SecretStr(sentinel),
        organization_id=org_id,
        provider="openai",
        kek_provider=kek_provider,
    )
    p2 = encrypt_byok_secret(
        sentinel,
        organization_id=org_id,
        provider="openai",
        kek_provider=kek_provider,
    )

    assert p1.kek_version == "v1"
    assert len(p1.nonce) == 12
    assert p1.nonce != p2.nonce
    assert p1.encrypted_dek != p2.encrypted_dek
    assert p1.encrypted_secret != p2.encrypted_secret
    assert sentinel.encode("utf-8") not in p1.encrypted_secret

    decrypted = decrypt_byok_secret(
        encrypted_secret=p1.encrypted_secret,
        encrypted_dek=p1.encrypted_dek,
        nonce=p1.nonce,
        kek_version=p1.kek_version,
        organization_id=org_id,
        provider="openai",
        kek_provider=kek_provider,
    )
    assert isinstance(decrypted, SecretStr)
    assert decrypted.get_secret_value() == sentinel


def test_aad_binding_rejects_wrong_org_wrong_provider_and_tampering() -> None:
    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    kek_provider, _ = _make_kek_provider()
    payload = encrypt_byok_secret(
        "sk-sentinel-aad-test",
        organization_id=org_a,
        provider="gemini",
        kek_provider=kek_provider,
    )

    # Wrong organization
    with pytest.raises(BYOKDecryptionError):
        decrypt_byok_secret(
            encrypted_secret=payload.encrypted_secret,
            encrypted_dek=payload.encrypted_dek,
            nonce=payload.nonce,
            kek_version=payload.kek_version,
            organization_id=org_b,
            provider="gemini",
            kek_provider=kek_provider,
        )

    # Wrong provider
    with pytest.raises(BYOKDecryptionError):
        decrypt_byok_secret(
            encrypted_secret=payload.encrypted_secret,
            encrypted_dek=payload.encrypted_dek,
            nonce=payload.nonce,
            kek_version=payload.kek_version,
            organization_id=org_a,
            provider="claude",
            kek_provider=kek_provider,
        )

    # Tampered ciphertext
    tampered_ct = bytes([payload.encrypted_secret[0] ^ 0xFF]) + payload.encrypted_secret[1:]
    with pytest.raises(BYOKDecryptionError):
        decrypt_byok_secret(
            encrypted_secret=tampered_ct,
            encrypted_dek=payload.encrypted_dek,
            nonce=payload.nonce,
            kek_version=payload.kek_version,
            organization_id=org_a,
            provider="gemini",
            kek_provider=kek_provider,
        )

    # Tampered nonce
    tampered_nonce = bytes([payload.nonce[0] ^ 0xFF]) + payload.nonce[1:]
    with pytest.raises(BYOKDecryptionError):
        decrypt_byok_secret(
            encrypted_secret=payload.encrypted_secret,
            encrypted_dek=payload.encrypted_dek,
            nonce=tampered_nonce,
            kek_version=payload.kek_version,
            organization_id=org_a,
            provider="gemini",
            kek_provider=kek_provider,
        )

    # Tampered wrapped DEK
    tampered_dek = payload.encrypted_dek[:-1] + bytes([payload.encrypted_dek[-1] ^ 0xFF])
    with pytest.raises(BYOKDecryptionError):
        decrypt_byok_secret(
            encrypted_secret=payload.encrypted_secret,
            encrypted_dek=tampered_dek,
            nonce=payload.nonce,
            kek_version=payload.kek_version,
            organization_id=org_a,
            provider="gemini",
            kek_provider=kek_provider,
        )


def test_kek_configuration_validation_fails_closed() -> None:
    import json

    # Missing keyring
    with pytest.raises(BYOKConfigurationError):
        EnvKeyringKEKProvider.from_raw_config(active_version="v1", keyring_json="")

    # Invalid JSON
    with pytest.raises(BYOKConfigurationError):
        EnvKeyringKEKProvider.from_raw_config(active_version="v1", keyring_json="{bad")

    # Malformed base64
    with pytest.raises(BYOKConfigurationError):
        EnvKeyringKEKProvider.from_raw_config(
            active_version="v1",
            keyring_json=json.dumps({"v1": "not-valid-b64!"}),
        )

    # Wrong key length (16 bytes instead of 32)
    short_key = base64.b64encode(os.urandom(16)).decode("ascii")
    with pytest.raises(BYOKConfigurationError):
        EnvKeyringKEKProvider.from_raw_config(
            active_version="v1",
            keyring_json=json.dumps({"v1": short_key}),
        )

    # Active version missing from keyring
    with pytest.raises(BYOKConfigurationError):
        EnvKeyringKEKProvider.from_raw_config(
            active_version="v2",
            keyring_json=json.dumps({"v1": _b64_key()}),
        )

    # Unsupported provider / format in AAD
    with pytest.raises(BYOKEncryptionError):
        build_byok_aad(uuid.uuid4(), "groq")
    with pytest.raises(BYOKEncryptionError):
        build_byok_aad(uuid.uuid4(), "openai", format_version="v99")


def test_kek_rotation_historical_decryption_and_dek_rewrap() -> None:
    org_id = uuid.uuid4()
    k1_bytes = os.urandom(32)
    k2_bytes = os.urandom(32)

    p_v1 = EnvKeyringKEKProvider(active_version="v1", keyring={"v1": k1_bytes})
    payload_v1 = encrypt_byok_secret(
        "sk-ant-sentinel-rotate",
        organization_id=org_id,
        provider="claude",
        kek_provider=p_v1,
    )
    assert payload_v1.kek_version == "v1"

    # Active KEK rotates to v2 while v1 remains in keyring for historical decryption
    p_v2 = EnvKeyringKEKProvider(
        active_version="v2",
        keyring={"v1": k1_bytes, "v2": k2_bytes},
    )

    # Historical v1 record still decrypts
    dec_hist = decrypt_byok_secret(
        encrypted_secret=payload_v1.encrypted_secret,
        encrypted_dek=payload_v1.encrypted_dek,
        nonce=payload_v1.nonce,
        kek_version="v1",
        organization_id=org_id,
        provider="claude",
        kek_provider=p_v2,
    )
    assert dec_hist.get_secret_value() == "sk-ant-sentinel-rotate"

    # Wrong KEK version fails closed
    with pytest.raises(BYOKConfigurationError):
        decrypt_byok_secret(
            encrypted_secret=payload_v1.encrypted_secret,
            encrypted_dek=payload_v1.encrypted_dek,
            nonce=payload_v1.nonce,
            kek_version="v99",
            organization_id=org_id,
            provider="claude",
            kek_provider=p_v2,
        )

    # Re-wrap DEK to v2 without re-encrypting encrypted_secret
    new_dek, new_ver = rewrap_byok_dek(
        encrypted_dek=payload_v1.encrypted_dek,
        current_kek_version="v1",
        organization_id=org_id,
        provider="claude",
        kek_provider=p_v2,
    )
    assert new_ver == "v2"

    # Now v2-only keyring can decrypt using the rewrapped DEK
    p_v2_only = EnvKeyringKEKProvider(active_version="v2", keyring={"v2": k2_bytes})
    dec_rewrapped = decrypt_byok_secret(
        encrypted_secret=payload_v1.encrypted_secret,
        encrypted_dek=new_dek,
        nonce=payload_v1.nonce,
        kek_version=new_ver,
        organization_id=org_id,
        provider="claude",
        kek_provider=p_v2_only,
    )
    assert dec_rewrapped.get_secret_value() == "sk-ant-sentinel-rotate"


def test_secrets_and_keks_never_leak_in_repr_logs_or_exceptions(caplog: pytest.LogCaptureFixture) -> None:
    org_id = uuid.uuid4()
    kek_b64 = _b64_key()
    kek_provider = EnvKeyringKEKProvider(
        active_version="v1",
        keyring={"v1": base64.b64decode(kek_b64)},
    )
    sentinel = "sk-super-secret-sentinel-do-not-leak-777"

    with caplog.at_level(logging.DEBUG):
        payload = encrypt_byok_secret(
            SecretStr(sentinel),
            organization_id=org_id,
            provider="openai",
            kek_provider=kek_provider,
        )
        model = OrganizationAIProviderKey(
            id=uuid.uuid4(),
            organization_id=org_id,
            provider="openai",
            encrypted_secret=payload.encrypted_secret,
            encrypted_dek=payload.encrypted_dek,
            nonce=payload.nonce,
            kek_version=payload.kek_version,
            status="active",
        )

        # Trigger decryption error
        with pytest.raises(BYOKDecryptionError) as exc_info:
            decrypt_byok_secret(
                encrypted_secret=b"tampered",
                encrypted_dek=payload.encrypted_dek,
                nonce=payload.nonce,
                kek_version=payload.kek_version,
                organization_id=org_id,
                provider="openai",
                kek_provider=kek_provider,
            )

    combined = " ".join(
        [
            repr(payload),
            repr(kek_provider),
            repr(model),
            str(exc_info.value),
            caplog.text,
        ]
    )
    assert sentinel not in combined
    assert kek_b64 not in combined
