"""Offline model, constraint, and migration-integrity tests for Stage F.3."""

from __future__ import annotations

import importlib.util
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

from app.db.base import Base
from app.models import register_all_models
from app.models.runtime_config_and_sessions import (
    BYOK_PROVIDER_IDS,
    CANONICAL_PROVIDER_IDS,
    CHATBOT_BILLING_MODES,
    ChatbotProviderConfig,
    ConversationSession,
    PrepaidSessionPack,
    SessionAllowance,
)

API_DIR = Path(__file__).resolve().parents[1]
MIGRATION_PATH = (
    API_DIR
    / "alembic"
    / "versions"
    / "20261226_0035_a0b1c2d3e4f9_add_provider_config_sessions_and_account_discovery.py"
)


def _constraint_names(table_name: str) -> set[str]:
    table = Base.metadata.tables[table_name]
    return {c.name for c in table.constraints if c.name}


def _index_names(table_name: str) -> set[str]:
    table = Base.metadata.tables[table_name]
    return {idx.name for idx in table.indexes if idx.name}


def test_stage_f3_models_registered_and_constants() -> None:
    register_all_models()
    for name in (
        "chatbot_provider_configs",
        "session_allowances",
        "prepaid_session_packs",
        "conversation_sessions",
    ):
        assert name in Base.metadata.tables

    assert CHATBOT_BILLING_MODES == ("managed", "byok")
    assert CANONICAL_PROVIDER_IDS == ("openai", "gemini", "claude", "groq", "mock")
    assert BYOK_PROVIDER_IDS == ("openai", "gemini", "claude")


def test_chatbot_provider_config_constraints() -> None:
    table = ChatbotProviderConfig.__table__
    names = _constraint_names(table.name)
    assert "fk_chatbot_provider_cfg_chatbot_org" in names
    assert "fk_chatbot_provider_cfg_org_key" in names
    assert "ck_chatbot_provider_cfg_billing_mode" in names
    assert "ck_chatbot_provider_cfg_provider" in names
    assert "ck_chatbot_provider_cfg_model_non_empty" in names
    assert "ck_chatbot_provider_cfg_mode_key_pairing" in names
    # No credential material stored in this table
    col_names = set(table.c.keys())
    for forbidden in ("api_key", "encrypted_secret", "encrypted_dek", "nonce", "kek_version"):
        assert forbidden not in col_names
    assert table.c.chatbot_id.unique is True


def test_session_accounting_constraints_and_indexes() -> None:
    sa_names = _constraint_names(SessionAllowance.__table__.name)
    assert "uq_session_allowances_org_period" in sa_names
    assert "uq_session_allowances_identity" in sa_names
    assert "ck_session_allowances_non_negative" in sa_names
    assert "ck_session_allowances_balance" in sa_names

    pp_names = _constraint_names(PrepaidSessionPack.__table__.name)
    assert "uq_prepaid_session_packs_org_ref" in pp_names
    assert "uq_prepaid_session_packs_identity" in pp_names
    assert "ck_prepaid_session_packs_balance" in pp_names
    assert "ix_prepaid_session_packs_fifo" in _index_names(PrepaidSessionPack.__table__.name)

    cs_names = _constraint_names(ConversationSession.__table__.name)
    assert "fk_conv_sessions_conversation_identity" in cs_names
    assert "fk_conv_sessions_allowance_identity" in cs_names
    assert "fk_conv_sessions_prepaid_pack_identity" in cs_names
    assert "uq_conv_sessions_org_idempotency" in cs_names
    assert "ck_conv_sessions_source_fk_pairing" in cs_names
    assert "ck_conv_sessions_window" in cs_names
    assert "uq_conversation_sessions_single_active" in _index_names(
        ConversationSession.__table__.name
    )


def test_alembic_single_head_and_migration_security_clauses() -> None:
    cfg = Config(str(API_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(API_DIR / "alembic"))
    script = ScriptDirectory.from_config(cfg)
    assert script.get_heads() == ["b1c2d3e4f5a0"]

    spec = importlib.util.spec_from_file_location("mig_f3", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.revision == "a0b1c2d3e4f9"
    assert mod.down_revision == "f9a0b1c2d3e8"

    src = MIGRATION_PATH.read_text(encoding="utf-8")
    assert "ENABLE ROW LEVEL SECURITY" in src
    assert "SECURITY DEFINER" in src
    assert "SET search_path = ''" in src
    assert "billing_ledger.list_credit_accounts" in src
    assert "billing_ledger._verify_account_discovery_token" in src
    assert "trg_chatbot_provider_cfg_validate_key" in src
    assert "downgrade()" in src
