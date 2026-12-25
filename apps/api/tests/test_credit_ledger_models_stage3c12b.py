"""Unit metadata tests for Stage 3C.1.2B.2 credit ledger SQLAlchemy models & migration."""

from __future__ import annotations

import ast
from pathlib import Path

from app.models.credit_ledger import (
    CREDIT_ACCOUNT_STATUSES,
    CREDIT_LEDGER_ENTRY_TYPES,
    CREDIT_LIFECYCLE_EVENT_TYPES,
    CreditAccount,
    CreditAccountLifecycleEvent,
    CreditLedgerEntry,
)


def test_credit_ledger_model_tables_and_enums() -> None:
    assert CreditAccount.__tablename__ == "credit_accounts"
    assert CreditLedgerEntry.__tablename__ == "credit_ledger_entries"
    assert CreditAccountLifecycleEvent.__tablename__ == "credit_account_lifecycle_events"

    assert set(CREDIT_ACCOUNT_STATUSES) == {"active", "closing", "closed"}
    assert set(CREDIT_LEDGER_ENTRY_TYPES) == {
        "trial_grant",
        "renewal_grant",
        "reserve",
        "consume",
        "release",
        "release_and_expire",
        "expiry",
        "overrun",
        "reversal",
    }
    assert set(CREDIT_LIFECYCLE_EVENT_TYPES) == {
        "provisioned",
        "expired_to_closing",
        "expired_to_closed",
        "closed_on_final_settlement",
    }


def test_credit_ledger_model_constraints_present() -> None:
    acct_constraints = {c.name for c in CreditAccount.__table__.constraints if c.name}
    assert "uq_credit_accounts_identity" in acct_constraints
    assert "uq_credit_accounts_org_period_pool" in acct_constraints
    assert "ck_credit_accounts_available_non_negative" in acct_constraints
    assert "ck_credit_accounts_non_active_zero_available" in acct_constraints
    assert "ck_credit_accounts_closed_zero_reserved" in acct_constraints

    ledger_constraints = {c.name for c in CreditLedgerEntry.__table__.constraints if c.name}
    assert "fk_credit_ledger_account_full_identity" in ledger_constraints
    assert "uq_credit_ledger_full_identity" in ledger_constraints
    assert "uq_credit_ledger_org_idempotency_key" in ledger_constraints
    assert "fk_credit_ledger_reverses_full_identity" in ledger_constraints
    assert "ck_credit_ledger_amount_positive" in ledger_constraints
    assert "ck_credit_ledger_reversal_pairing" in ledger_constraints

    lifecycle_constraints = {
        c.name for c in CreditAccountLifecycleEvent.__table__.constraints if c.name
    }
    assert "fk_lifecycle_account_full_identity" in lifecycle_constraints
    assert "fk_lifecycle_ledger_full_identity" in lifecycle_constraints
    assert "uq_credit_lifecycle_org_idempotency" in lifecycle_constraints
    assert "ck_lifecycle_expiry_ledger_link" in lifecycle_constraints


def test_credit_ledger_migration_revision_and_security_clauses() -> None:
    mig_path = (
        Path(__file__).resolve().parents[1]
        / "alembic"
        / "versions"
        / "20261225_1515_e8f9a0b1c2d7_add_credit_ledger_foundation.py"
    )
    source = mig_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    assigns = {}
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            assigns[node.target.id] = ast.literal_eval(node.value)
    assert assigns["revision"] == "e8f9a0b1c2d7"
    assert assigns["down_revision"] == "d7e8f9a0b1c6"

    # Security requirements verified in migration DDL
    assert "CREATE SCHEMA IF NOT EXISTS billing_ledger AUTHORIZATION aptlyst_migrator" in source
    assert "SECURITY DEFINER" in source
    assert "SET search_path = ''" in source
    assert "DEFERRABLE INITIALLY DEFERRED" in source
    assert "BEFORE UPDATE OR DELETE ON public.credit_ledger_entries" in source
    assert "BEFORE TRUNCATE ON public.credit_ledger_entries" in source
    assert "BEFORE UPDATE OR DELETE ON public.credit_account_lifecycle_events" in source
    assert "BEFORE TRUNCATE ON public.credit_account_lifecycle_events" in source
    assert "ENABLE ROW LEVEL SECURITY" in source
    assert "CREATE POLICY" not in source
