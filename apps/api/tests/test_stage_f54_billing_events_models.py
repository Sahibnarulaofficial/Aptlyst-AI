"""Offline model and Alembic metadata tests for Stage F.5.4."""

from __future__ import annotations

from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import CheckConstraint, UniqueConstraint

from app.models import MODEL_MODULE_NAMES
from app.models.internal_billing_event import (
    INTERNAL_BILLING_EVENT_ENVIRONMENTS,
    INTERNAL_BILLING_EVENT_STATUSES,
    InternalBillingEventRecord,
)
from app.models.subscription import Subscription


def test_internal_billing_event_model_registered_and_constrained() -> None:
    assert "app.models.internal_billing_event" in MODEL_MODULE_NAMES
    tbl = InternalBillingEventRecord.__table__
    assert tbl.name == "internal_billing_events"
    expected_cols = {
        "id",
        "organization_id",
        "subscription_id",
        "environment",
        "source",
        "idempotency_key",
        "event_type",
        "payload_sha256",
        "status",
        "attempts",
        "last_error",
        "effective_at",
        "lease_token",
        "lease_expires_at",
        "next_retry_at",
        "processed_at",
        "created_at",
        "updated_at",
    }
    assert expected_cols == set(tbl.c.keys())

    uqs = {
        c.name: tuple(col.name for col in c.columns)
        for c in tbl.constraints
        if isinstance(c, UniqueConstraint)
    }
    assert uqs["uq_internal_billing_events_identity"] == (
        "organization_id",
        "environment",
        "source",
        "idempotency_key",
    )

    checks = {c.name for c in tbl.constraints if isinstance(c, CheckConstraint)}
    assert {
        "ck_internal_billing_events_environment",
        "ck_internal_billing_events_source_non_empty",
        "ck_internal_billing_events_idempotency_non_empty",
        "ck_internal_billing_events_event_type_non_empty",
        "ck_internal_billing_events_payload_sha256_hex",
        "ck_internal_billing_events_status",
        "ck_internal_billing_events_attempts_non_negative",
    }.issubset(checks)

    assert INTERNAL_BILLING_EVENT_ENVIRONMENTS == ("test", "live")
    assert INTERNAL_BILLING_EVENT_STATUSES == (
        "received",
        "processing",
        "applied",
        "failed_retryable",
        "dead_letter",
        "conflicting_payload",
    )


def test_subscription_inactive_since_column_nullable_no_default() -> None:
    col = Subscription.__table__.c["inactive_since"]
    assert col.nullable is True
    assert col.type.timezone is True
    assert col.default is None
    assert col.server_default is None


def test_alembic_single_head_is_stage_f54() -> None:
    api_dir = Path(__file__).resolve().parent.parent
    cfg = Config(str(api_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(api_dir / "alembic"))
    script = ScriptDirectory.from_config(cfg)
    assert script.get_heads() == ["e4f5a6b7c8d3"]
    rev = script.get_revision("e4f5a6b7c8d3")
    assert rev is not None and rev.down_revision == "d3e4f5a6b7c2"
