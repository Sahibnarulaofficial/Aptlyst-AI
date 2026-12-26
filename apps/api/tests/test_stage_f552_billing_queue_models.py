"""Offline model & Alembic metadata tests for Stage F.5.5.2 billing event queue."""

from __future__ import annotations

from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import CheckConstraint, UniqueConstraint

from app.models.internal_billing_event import (
    InternalBillingEventConflictRecord,
    InternalBillingEventRecord,
)


def test_event_queue_constraints_and_partial_index() -> None:
    tbl = InternalBillingEventRecord.__table__
    checks = {c.name for c in tbl.constraints if isinstance(c, CheckConstraint)}
    assert {
        "ck_internal_billing_events_lease_pairing",
        "ck_internal_billing_events_processed_at_terminal",
        "ck_internal_billing_events_next_retry_state",
    }.issubset(checks)

    idx_names = {idx.name for idx in tbl.indexes}
    assert "ix_internal_billing_events_claimable" in idx_names


def test_conflict_audit_model_constraints() -> None:
    tbl = InternalBillingEventConflictRecord.__table__
    assert tbl.name == "internal_billing_event_conflicts"
    uqs = {
        c.name: tuple(col.name for col in c.columns)
        for c in tbl.constraints
        if isinstance(c, UniqueConstraint)
    }
    assert uqs["uq_ibe_conflicts_event_incoming"] == (
        "original_event_id",
        "incoming_payload_sha256",
    )
    checks = {c.name for c in tbl.constraints if isinstance(c, CheckConstraint)}
    assert {
        "ck_ibe_conflicts_orig_sha256_hex",
        "ck_ibe_conflicts_incoming_sha256_hex",
        "ck_ibe_conflicts_hashes_differ",
        "ck_ibe_conflicts_reason_non_empty",
    }.issubset(checks)


def test_alembic_single_head_is_stage_f552() -> None:
    api_dir = Path(__file__).resolve().parent.parent
    cfg = Config(str(api_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(api_dir / "alembic"))
    script = ScriptDirectory.from_config(cfg)
    assert script.get_heads() == ["e4f5a6b7c8d3"]
    rev = script.get_revision("e4f5a6b7c8d3")
    assert rev is not None and rev.down_revision == "d3e4f5a6b7c2"
