"""Public-route tenant provenance regression tests (Stages 3C.1.1.7, 3C.1.1.8 & 3C.1.1.9).

Proves create_visitor_message derives expected_tenant_org_id strictly from the
persisted Chatbot record loaded by bot_id, and never from client-supplied data.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
import uuid
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException, Response
import pytest
from sqlalchemy import and_, or_, select
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import (
    BinaryExpression,
    BindParameter,
    BooleanClauseList,
    ColumnClause,
    UnaryExpression,
)

from app.api.public_chatbots import create_visitor_message
from app.auth.visitor_session import VisitorSession
from app.config import settings
from app.models.chatbot import Chatbot, ChatbotStatus
from app.models.conversation import Conversation, ConversationStatus
from app.schemas.conversation import GenerationStatus, VisitorMessageCreate
from app.services.llm.orchestrator import OrchestratorErrorCode


class _ScalarResult:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class _RouteFakeDb:
    def __init__(self, execute_results):
        self._execute_results = list(execute_results)
        self.added = []

    async def execute(self, stmt):
        if not self._execute_results:
            return _ScalarResult(None)
        return _ScalarResult(self._execute_results.pop(0))

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        return None

    async def refresh(self, obj):
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        if getattr(obj, "created_at", None) is None:
            obj.created_at = datetime.now(timezone.utc)


def _make_request(*, extra_headers: dict[str, str] | None = None):
    headers = {"content-type": "application/json"}
    if extra_headers:
        headers.update(extra_headers)
    return SimpleNamespace(
        headers=headers,
        client=SimpleNamespace(host="127.0.0.1"),
        body=AsyncMock(return_value=b'{"content":"hello"}'),
    )


def test_visitor_message_create_schema_exposes_no_organization_id() -> None:
    fields = set(VisitorMessageCreate.model_fields.keys())
    assert "organization_id" not in fields
    assert "tenant_id" not in fields
    assert "org_id" not in fields
    assert "provider" not in fields
    assert "model" not in fields


@pytest.mark.asyncio
async def test_public_route_passes_persisted_chatbot_org_id_ignoring_spoofed_headers(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "llm_provider", "mock")

    real_org_id = uuid.uuid4()
    attacker_org_id = uuid.uuid4()
    bot_id = uuid.uuid4()
    conv_id = uuid.uuid4()

    bot = SimpleNamespace(
        id=bot_id,
        organization_id=real_org_id,
        status=ChatbotStatus.active,
        instructions="Helpful assistant.",
    )
    conv = SimpleNamespace(
        id=conv_id,
        organization_id=real_org_id,
        chatbot_id=bot_id,
        status=ConversationStatus.active,
    )
    session = VisitorSession(
        bot_id=bot_id,
        conversation_id=conv_id,
        visitor_id="vis_1",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    db = _RouteFakeDb([bot, conv])
    captured: dict = {}

    async def fake_orch(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            status=GenerationStatus.failed,
            reply_message=None,
            error_code=OrchestratorErrorCode.PROVIDER_ENTITLEMENT_BLOCKED,
            error_message="blocked",
        )

    with (
        patch("app.api.public_chatbots.check_rate_limit", new=AsyncMock()),
        patch("app.api.public_chatbots.orchestrate_assistant_reply", side_effect=fake_orch),
    ):
        resp = await create_visitor_message(
            bot_id=bot_id,
            conversation_id=conv_id,
            body=VisitorMessageCreate(content="Hello route provenance"),
            request=_make_request(
                extra_headers={
                    "x-organization-id": str(attacker_org_id),
                    "x-tenant-id": str(attacker_org_id),
                }
            ),  # type: ignore[arg-type]
            response=Response(),
            db=db,  # type: ignore[arg-type]
            session=session,
        )

    assert captured["chatbot"].id == bot_id
    assert captured["chatbot"].organization_id == real_org_id
    assert captured["expected_tenant_org_id"] == real_org_id
    assert captured["expected_tenant_org_id"] != attacker_org_id
    assert resp.generation_status == GenerationStatus.failed


@pytest.mark.asyncio
async def test_public_route_missing_or_inactive_bot_never_invokes_orchestrator(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "environment", "production")
    bot_id = uuid.uuid4()
    conv_id = uuid.uuid4()
    session = VisitorSession(
        bot_id=bot_id,
        conversation_id=conv_id,
        visitor_id="vis_1",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    mock_orch = AsyncMock()

    with (
        patch("app.api.public_chatbots.check_rate_limit", new=AsyncMock()),
        patch("app.api.public_chatbots.orchestrate_assistant_reply", new=mock_orch),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await create_visitor_message(
                bot_id=bot_id,
                conversation_id=conv_id,
                body=VisitorMessageCreate(content="Should 404"),
                request=_make_request(),  # type: ignore[arg-type]
                response=Response(),
                db=_RouteFakeDb([None]),  # type: ignore[arg-type]
                session=session,
            )

    assert exc_info.value.status_code == 404
    mock_orch.assert_not_called()


@pytest.mark.asyncio
async def test_public_route_mismatched_conversation_never_invokes_orchestrator(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "environment", "production")
    bot_id = uuid.uuid4()
    conv_id = uuid.uuid4()
    bot = SimpleNamespace(
        id=bot_id,
        organization_id=uuid.uuid4(),
        status=ChatbotStatus.active,
        instructions="Helpful assistant.",
    )
    session = VisitorSession(
        bot_id=bot_id,
        conversation_id=conv_id,
        visitor_id="vis_1",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    mock_orch = AsyncMock()

    with (
        patch("app.api.public_chatbots.check_rate_limit", new=AsyncMock()),
        patch("app.api.public_chatbots.orchestrate_assistant_reply", new=mock_orch),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await create_visitor_message(
                bot_id=bot_id,
                conversation_id=conv_id,
                body=VisitorMessageCreate(content="Cross conv attempt"),
                request=_make_request(),  # type: ignore[arg-type]
                response=Response(),
                db=_RouteFakeDb([bot, None]),  # type: ignore[arg-type]
                session=session,
            )

    assert exc_info.value.status_code == 404
    mock_orch.assert_not_called()


# =============================================================================
# Stage 3C.1.1.9 — SQLAlchemy AST Predicate Semantics Helpers
# =============================================================================


def _get_single_table_name(stmt) -> str:
    """Return the queried table name from a single-table SELECT statement."""
    froms = stmt.get_final_froms()
    if len(froms) != 1 or not hasattr(froms[0], "name"):
        raise AssertionError(f"Expected single-table SELECT, got froms={froms!r}")
    return str(froms[0].name)


def _extract_column_ref(expr) -> tuple[str, str] | None:
    """Return (table_name, column_name) if expr is a SQLAlchemy column element."""
    if isinstance(expr, ColumnClause) and getattr(expr, "table", None) is not None:
        return (str(expr.table.name), str(expr.name))
    return None


def _extract_bound_value(expr) -> tuple[bool, Any]:
    """Return (True, value) if expr is a BindParameter literal value."""
    if isinstance(expr, BindParameter):
        return (True, expr.value)
    return (False, None)


def _eval_sql_expr(expr, row_table: str, row: Any) -> bool:
    """Recursively evaluate a SQLAlchemy Boolean expression tree against an in-memory row."""
    if isinstance(expr, BooleanClauseList):
        if expr.operator is operators.and_:
            return all(_eval_sql_expr(clause, row_table, row) for clause in expr.clauses)
        if expr.operator is operators.or_:
            return any(_eval_sql_expr(clause, row_table, row) for clause in expr.clauses)
        raise AssertionError(f"Unsupported BooleanClauseList operator: {expr.operator!r}")

    if isinstance(expr, UnaryExpression):
        if expr.operator in (operators.inv, operators.not_):
            return not _eval_sql_expr(expr.element, row_table, row)
        raise AssertionError(f"Unsupported UnaryExpression operator: {expr.operator!r}")

    if isinstance(expr, BinaryExpression):
        if expr.operator is operators.and_:
            return _eval_sql_expr(expr.left, row_table, row) and _eval_sql_expr(
                expr.right, row_table, row
            )
        if expr.operator is operators.or_:
            return _eval_sql_expr(expr.left, row_table, row) or _eval_sql_expr(
                expr.right, row_table, row
            )

        left_col = _extract_column_ref(expr.left)
        right_col = _extract_column_ref(expr.right)
        left_is_val, left_val = _extract_bound_value(expr.left)
        right_is_val, right_val = _extract_bound_value(expr.right)

        if left_col is not None and right_is_val:
            col_table, col_name = left_col
            expected_val = right_val
        elif right_col is not None and left_is_val:
            col_table, col_name = right_col
            expected_val = left_val
        else:
            raise AssertionError(f"Unsupported BinaryExpression operands: {expr!r}")

        if col_table != row_table:
            raise AssertionError(
                f"Column table mismatch: expression references {col_table}.{col_name}, row is {row_table}"
            )
        actual_val = getattr(row, col_name)
        if expr.operator is operators.eq:
            return actual_val == expected_val
        if expr.operator is operators.ne:
            return actual_val != expected_val
        raise AssertionError(f"Unsupported comparison operator: {expr.operator!r}")

    raise AssertionError(f"Unsupported SQLAlchemy expression node: {type(expr).__name__} ({expr!r})")


def _collect_and_conjuncts(expr) -> list[Any]:
    """Flatten top-level AND nodes into a list of conjunct expressions.

    OR nodes are NOT flattened so an OR predicate fails semantic AND verification.
    """
    if isinstance(expr, BooleanClauseList) and expr.operator is operators.and_:
        result: list[Any] = []
        for clause in expr.clauses:
            result.extend(_collect_and_conjuncts(clause))
        return result
    if isinstance(expr, BinaryExpression) and expr.operator is operators.and_:
        return _collect_and_conjuncts(expr.left) + _collect_and_conjuncts(expr.right)
    return [expr]


def _extract_equality_predicate(expr) -> tuple[str, str, Any] | None:
    """If expr is `table.col == literal`, return (table, col, literal); otherwise None."""
    if not isinstance(expr, BinaryExpression) or expr.operator is not operators.eq:
        return None
    left_col = _extract_column_ref(expr.left)
    right_col = _extract_column_ref(expr.right)
    left_is_val, left_val = _extract_bound_value(expr.left)
    right_is_val, right_val = _extract_bound_value(expr.right)
    if left_col is not None and right_is_val:
        return (left_col[0], left_col[1], right_val)
    if right_col is not None and left_is_val:
        return (right_col[0], right_col[1], left_val)
    return None


def _assert_where_requires_and_equalities(
    stmt,
    *,
    table_name: str,
    required_equalities: dict[str, Any],
) -> None:
    """Assert SELECT statement queries `table_name` and AND-requires all `required_equalities`."""
    actual_table = _get_single_table_name(stmt)
    assert actual_table == table_name, f"Expected table {table_name!r}, got {actual_table!r}"

    criteria = tuple(stmt._where_criteria)
    assert criteria, f"Query on {table_name!r} has no WHERE criteria"

    root = criteria[0] if len(criteria) == 1 else and_(*criteria)
    conjuncts = _collect_and_conjuncts(root)

    found_equalities: dict[tuple[str, str], list[Any]] = {}
    for conjunct in conjuncts:
        eq = _extract_equality_predicate(conjunct)
        if eq is not None:
            col_table, col_name, val = eq
            found_equalities.setdefault((col_table, col_name), []).append(val)

    for col_name, expected_val in required_equalities.items():
        key = (table_name, col_name)
        assert key in found_equalities, (
            f"Query on {table_name!r} does not AND-require equality on {table_name}.{col_name}"
        )
        assert expected_val in found_equalities[key], (
            f"Query on {table_name!r} checks {table_name}.{col_name} against "
            f"{found_equalities[key]!r}, expected {expected_val!r}"
        )


def _execute_stmt_against_rows(stmt, table_name: str, rows: list[Any]):
    """Evaluate stmt's actual SQLAlchemy WHERE expression tree against in-memory rows."""
    actual_table = _get_single_table_name(stmt)
    assert actual_table == table_name, f"Expected table {table_name!r}, got {actual_table!r}"

    criteria = tuple(stmt._where_criteria)
    root = and_(*criteria) if criteria else None
    matched = [
        row
        for row in rows
        if root is None or _eval_sql_expr(root, table_name, row)
    ]
    assert len(matched) <= 1, f"Expected scalar_one_or_none, got {len(matched)} rows"
    return _ScalarResult(matched[0] if matched else None)


# =============================================================================
# Stage 3C.1.1.8 & 3C.1.1.9 — Semantic Negative Cases (A–D)
# =============================================================================


@pytest.mark.asyncio
async def test_public_route_ignores_spoofed_org_fields_in_request_body(monkeypatch) -> None:
    """Test A: extra client-supplied organization_id/tenant_id/org_id cannot override persisted bot org."""
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "llm_provider", "mock")

    real_org_id = uuid.uuid4()
    attacker_org_id = uuid.uuid4()
    bot_id = uuid.uuid4()
    conv_id = uuid.uuid4()

    parsed_body = VisitorMessageCreate.model_validate(
        {
            "content": "Attempt body spoof",
            "organization_id": str(attacker_org_id),
            "tenant_id": str(attacker_org_id),
            "org_id": str(attacker_org_id),
        }
    )
    assert not hasattr(parsed_body, "organization_id")
    assert not hasattr(parsed_body, "tenant_id")
    assert not hasattr(parsed_body, "org_id")

    bot = SimpleNamespace(
        id=bot_id,
        organization_id=real_org_id,
        status=ChatbotStatus.active,
        instructions="Helpful assistant.",
    )
    conv = SimpleNamespace(
        id=conv_id,
        organization_id=real_org_id,
        chatbot_id=bot_id,
        status=ConversationStatus.active,
    )
    session = VisitorSession(
        bot_id=bot_id,
        conversation_id=conv_id,
        visitor_id="vis_1",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    captured: dict = {}

    async def fake_orch(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            status=GenerationStatus.failed,
            reply_message=None,
            error_code=OrchestratorErrorCode.PROVIDER_ENTITLEMENT_BLOCKED,
            error_message="blocked",
        )

    with (
        patch("app.api.public_chatbots.check_rate_limit", new=AsyncMock()),
        patch("app.api.public_chatbots.orchestrate_assistant_reply", side_effect=fake_orch),
    ):
        resp = await create_visitor_message(
            bot_id=bot_id,
            conversation_id=conv_id,
            body=parsed_body,
            request=_make_request(),  # type: ignore[arg-type]
            response=Response(),
            db=_RouteFakeDb([bot, conv]),  # type: ignore[arg-type]
            session=session,
        )

    assert captured["chatbot"].organization_id == real_org_id
    assert captured["expected_tenant_org_id"] == real_org_id
    assert captured["expected_tenant_org_id"] != attacker_org_id
    assert resp.generation_status == GenerationStatus.failed


@pytest.mark.asyncio
async def test_public_route_inactive_chatbot_query_predicate_blocks_orchestrator(
    monkeypatch,
) -> None:
    """Test B: semantically verify chatbot query AND-requires id == bot_id AND status == active."""
    monkeypatch.setattr(settings, "environment", "production")
    bot_id = uuid.uuid4()
    conv_id = uuid.uuid4()
    inactive_bot = SimpleNamespace(
        id=bot_id,
        organization_id=uuid.uuid4(),
        status=ChatbotStatus.inactive,
        instructions="Inactive bot.",
    )
    seen_tables: list[str] = []

    class _AstEvaluatingBotDb:
        async def execute(self, stmt):
            table = _get_single_table_name(stmt)
            seen_tables.append(table)
            _assert_where_requires_and_equalities(
                stmt,
                table_name="chatbots",
                required_equalities={
                    "id": bot_id,
                    "status": ChatbotStatus.active,
                },
            )
            return _execute_stmt_against_rows(stmt, "chatbots", [inactive_bot])

    session = VisitorSession(
        bot_id=bot_id,
        conversation_id=conv_id,
        visitor_id="vis_1",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    mock_orch = AsyncMock()

    with (
        patch("app.api.public_chatbots.check_rate_limit", new=AsyncMock()),
        patch("app.api.public_chatbots.orchestrate_assistant_reply", new=mock_orch),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await create_visitor_message(
                bot_id=bot_id,
                conversation_id=conv_id,
                body=VisitorMessageCreate(content="Hello inactive bot"),
                request=_make_request(),  # type: ignore[arg-type]
                response=Response(),
                db=_AstEvaluatingBotDb(),  # type: ignore[arg-type]
                session=session,
            )

    assert exc_info.value.status_code == 404
    assert seen_tables == ["chatbots"]
    mock_orch.assert_not_called()


@pytest.mark.asyncio
async def test_public_route_conversation_from_other_chatbot_query_predicate_blocks_orchestrator(
    monkeypatch,
) -> None:
    """Test C: semantically verify conversation query AND-requires id == conv_id AND chatbot_id == bot_id."""
    monkeypatch.setattr(settings, "environment", "production")
    requested_bot_id = uuid.uuid4()
    other_bot_id = uuid.uuid4()
    conv_id = uuid.uuid4()
    active_bot = SimpleNamespace(
        id=requested_bot_id,
        organization_id=uuid.uuid4(),
        status=ChatbotStatus.active,
        instructions="Active bot.",
    )
    other_bot_conv = SimpleNamespace(
        id=conv_id,
        organization_id=uuid.uuid4(),
        chatbot_id=other_bot_id,
        status=ConversationStatus.active,
    )
    seen_tables: list[str] = []

    class _AstEvaluatingConvDb:
        async def execute(self, stmt):
            table = _get_single_table_name(stmt)
            seen_tables.append(table)
            if table == "chatbots":
                _assert_where_requires_and_equalities(
                    stmt,
                    table_name="chatbots",
                    required_equalities={
                        "id": requested_bot_id,
                        "status": ChatbotStatus.active,
                    },
                )
                return _execute_stmt_against_rows(stmt, "chatbots", [active_bot])
            if table == "conversations":
                _assert_where_requires_and_equalities(
                    stmt,
                    table_name="conversations",
                    required_equalities={
                        "id": conv_id,
                        "chatbot_id": requested_bot_id,
                    },
                )
                return _execute_stmt_against_rows(stmt, "conversations", [other_bot_conv])
            raise AssertionError(f"Unexpected table query: {table}")

    session = VisitorSession(
        bot_id=requested_bot_id,
        conversation_id=conv_id,
        visitor_id="vis_1",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    mock_orch = AsyncMock()

    with (
        patch("app.api.public_chatbots.check_rate_limit", new=AsyncMock()),
        patch("app.api.public_chatbots.orchestrate_assistant_reply", new=mock_orch),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await create_visitor_message(
                bot_id=requested_bot_id,
                conversation_id=conv_id,
                body=VisitorMessageCreate(content="Cross-bot conv attempt"),
                request=_make_request(),  # type: ignore[arg-type]
                response=Response(),
                db=_AstEvaluatingConvDb(),  # type: ignore[arg-type]
                session=session,
            )

    assert exc_info.value.status_code == 404
    assert seen_tables == ["chatbots", "conversations"]
    mock_orch.assert_not_called()


@pytest.mark.asyncio
async def test_public_route_null_persisted_org_id_rejected_by_production_orchestrator(
    monkeypatch,
) -> None:
    """Test D: active chatbot with null persisted organization_id fails closed at Phase 0 boundary."""
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "llm_provider", "mock")
    bot_id = uuid.uuid4()
    conv_id = uuid.uuid4()
    bot_with_null_org = SimpleNamespace(
        id=bot_id,
        organization_id=None,
        status=ChatbotStatus.active,
        instructions="Broken org bot.",
    )
    conv = SimpleNamespace(
        id=conv_id,
        organization_id=None,
        chatbot_id=bot_id,
        status=ConversationStatus.active,
    )
    session = VisitorSession(
        bot_id=bot_id,
        conversation_id=conv_id,
        visitor_id="vis_1",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    db = _RouteFakeDb([bot_with_null_org, conv])
    mock_cred = AsyncMock()

    with (
        patch("app.api.public_chatbots.check_rate_limit", new=AsyncMock()),
        patch("app.services.llm.orchestrator.resolve_authorized_llm_provider", new=mock_cred),
    ):
        resp = await create_visitor_message(
            bot_id=bot_id,
            conversation_id=conv_id,
            body=VisitorMessageCreate(content="Null org test"),
            request=_make_request(),  # type: ignore[arg-type]
            response=Response(),
            db=db,  # type: ignore[arg-type]
            session=session,
        )

    assert resp.generation_status == GenerationStatus.failed
    assert resp.assistant_reply is None
    mock_cred.assert_not_called()


# =============================================================================
# Stage 3C.1.1.9 — Mutation-Sensitivity Checks for Predicate Assertions
# =============================================================================


def test_chatbot_predicate_assertion_detects_mutations() -> None:
    """Prove missing predicate, OR semantics, wrong status, or inverted op all fail."""
    bot_id = uuid.uuid4()
    inactive_bot = SimpleNamespace(
        id=bot_id,
        organization_id=uuid.uuid4(),
        status=ChatbotStatus.inactive,
    )
    active_bot = SimpleNamespace(
        id=bot_id,
        organization_id=uuid.uuid4(),
        status=ChatbotStatus.active,
    )

    valid_stmt = select(Chatbot).where(
        Chatbot.id == bot_id,
        Chatbot.status == ChatbotStatus.active,
    )
    _assert_where_requires_and_equalities(
        valid_stmt,
        table_name="chatbots",
        required_equalities={"id": bot_id, "status": ChatbotStatus.active},
    )
    assert _execute_stmt_against_rows(valid_stmt, "chatbots", [inactive_bot]).scalar_one_or_none() is None
    assert _execute_stmt_against_rows(valid_stmt, "chatbots", [active_bot]).scalar_one_or_none() is active_bot

    mutations = [
        ("missing_status", select(Chatbot).where(Chatbot.id == bot_id)),
        ("missing_id", select(Chatbot).where(Chatbot.status == ChatbotStatus.active)),
        ("or_semantics", select(Chatbot).where(or_(Chatbot.id == bot_id, Chatbot.status == ChatbotStatus.active))),
        ("wrong_status", select(Chatbot).where(Chatbot.id == bot_id, Chatbot.status == ChatbotStatus.inactive)),
        ("inverted_status", select(Chatbot).where(Chatbot.id == bot_id, Chatbot.status != ChatbotStatus.active)),
    ]
    other_active_bot = SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        status=ChatbotStatus.active,
    )
    for name, mutated_stmt in mutations:
        with pytest.raises(AssertionError, match=r".+"):
            _assert_where_requires_and_equalities(
                mutated_stmt,
                table_name="chatbots",
                required_equalities={"id": bot_id, "status": ChatbotStatus.active},
            )
        if name == "missing_id":
            assert _execute_stmt_against_rows(
                mutated_stmt, "chatbots", [other_active_bot]
            ).scalar_one_or_none() is other_active_bot
        else:
            assert _execute_stmt_against_rows(
                mutated_stmt, "chatbots", [inactive_bot]
            ).scalar_one_or_none() is inactive_bot, f"Mutation {name!r} unexpectedly excluded inactive_bot"


def test_conversation_predicate_assertion_detects_mutations() -> None:
    """Prove missing predicate, OR semantics, wrong chatbot_id, or inverted op all fail."""
    requested_bot_id = uuid.uuid4()
    other_bot_id = uuid.uuid4()
    conv_id = uuid.uuid4()
    other_bot_conv = SimpleNamespace(
        id=conv_id,
        organization_id=uuid.uuid4(),
        chatbot_id=other_bot_id,
        status=ConversationStatus.active,
    )
    matching_conv = SimpleNamespace(
        id=conv_id,
        organization_id=uuid.uuid4(),
        chatbot_id=requested_bot_id,
        status=ConversationStatus.active,
    )

    valid_stmt = select(Conversation).where(
        Conversation.id == conv_id,
        Conversation.chatbot_id == requested_bot_id,
    )
    _assert_where_requires_and_equalities(
        valid_stmt,
        table_name="conversations",
        required_equalities={"id": conv_id, "chatbot_id": requested_bot_id},
    )
    assert _execute_stmt_against_rows(valid_stmt, "conversations", [other_bot_conv]).scalar_one_or_none() is None
    assert _execute_stmt_against_rows(valid_stmt, "conversations", [matching_conv]).scalar_one_or_none() is matching_conv

    mutations = [
        ("missing_chatbot_id", select(Conversation).where(Conversation.id == conv_id)),
        ("missing_id", select(Conversation).where(Conversation.chatbot_id == requested_bot_id)),
        (
            "or_semantics",
            select(Conversation).where(
                or_(Conversation.id == conv_id, Conversation.chatbot_id == requested_bot_id)
            ),
        ),
        (
            "wrong_chatbot_id",
            select(Conversation).where(
                Conversation.id == conv_id,
                Conversation.chatbot_id == other_bot_id,
            ),
        ),
        (
            "inverted_chatbot_id",
            select(Conversation).where(
                Conversation.id == conv_id,
                Conversation.chatbot_id != requested_bot_id,
            ),
        ),
    ]
    for name, mutated_stmt in mutations:
        with pytest.raises(AssertionError, match=r".+"):
            _assert_where_requires_and_equalities(
                mutated_stmt,
                table_name="conversations",
                required_equalities={"id": conv_id, "chatbot_id": requested_bot_id},
            )
        if name != "missing_id":
            assert _execute_stmt_against_rows(
                mutated_stmt, "conversations", [other_bot_conv]
            ).scalar_one_or_none() is other_bot_conv, f"Mutation {name!r} unexpectedly excluded other_bot_conv"

