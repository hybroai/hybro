"""Phase 7a production processing-status ownership gate.

The manifest is intentionally strict: every production ``send_processing_status``
call must either record run lifecycle state immediately before delivery, emit a
pre-recorded run event payload before delivery, or document why the call is
transport-only.
"""

from __future__ import annotations

import ast
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "tests" / "fixtures" / "phase7a_processing_status_callers.json"
PRODUCTION_ROOTS = ("api_gateway", "jobs", "chat", "conversation")
OBSOLETE_CALL_IDS: set[str] = set()
DELETED_PACKAGE_PATH_PREFIXES = ("config/", "infrastructure/", "modules/", "services/")
EXECUTION_STATUS_HELPERS = {"emit_room_processing_status"}


def _unparse(node: ast.AST | None) -> str | None:
    if node is None:
        return None
    return ast.unparse(node).strip()


def _keyword(call: ast.Call, name: str) -> ast.AST | None:
    for kw in call.keywords:
        if kw.arg == name:
            return kw.value
    return None


def _arg_or_kw(call: ast.Call, index: int, name: str) -> ast.AST | None:
    if len(call.args) > index:
        return call.args[index]
    return _keyword(call, name)


def _is_awaited(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> bool:
    current: ast.AST | None = node
    while current is not None:
        if isinstance(current, ast.Await):
            return True
        current = parents.get(current)
    return False


def _call_name(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    if isinstance(call.func, ast.Name):
        return call.func.id
    return None


def _call_expression(call: ast.Call) -> str:
    return _unparse(call) or ""


def _iter_child_calls(stmt: ast.AST, parents: dict[ast.AST, ast.AST]) -> list[ast.Call]:
    return [node for node in ast.walk(stmt) if isinstance(node, ast.Call)]


def _find_awaited_call(
    stmt: ast.AST,
    parents: dict[ast.AST, ast.AST],
    *,
    name: str,
) -> ast.Call | None:
    for call in _iter_child_calls(stmt, parents):
        if _call_name(call) == name and _is_awaited(call, parents):
            return call
    return None


def _direct_awaited_call(stmt: ast.stmt, *, name: str) -> ast.Call | None:
    value: ast.AST | None = None
    if isinstance(stmt, ast.Expr):
        value = stmt.value
    elif isinstance(stmt, ast.Assign):
        value = stmt.value
    if not isinstance(value, ast.Await) or not isinstance(value.value, ast.Call):
        return None
    call = value.value
    if _call_name(call) != name:
        return None
    return call


def _build_parents(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    return parents


def _enclosing_function(call: ast.Call, parents: dict[ast.AST, ast.AST]) -> str:
    names: list[str] = []
    current: ast.AST | None = call
    while current is not None:
        if isinstance(current, ast.FunctionDef | ast.AsyncFunctionDef):
            names.append(current.name)
        elif isinstance(current, ast.ClassDef):
            names.append(current.name)
        current = parents.get(current)
    names.reverse()
    return ".".join(names)


def _statement_context(
    call: ast.Call,
    parents: dict[ast.AST, ast.AST],
) -> tuple[list[ast.stmt], int]:
    current: ast.AST = call
    while current in parents:
        parent = parents[current]
        for _field, value in ast.iter_fields(parent):
            if isinstance(value, list) and current in value:
                if all(isinstance(item, ast.stmt) for item in value):
                    return value, value.index(current)  # type: ignore[arg-type]
        current = parent
    raise AssertionError(f"Could not find statement context for line {call.lineno}")


def _expr_equal(left: str | None, right: str | None) -> bool:
    if left == right:
        return True
    if left is None or right is None:
        return False
    try:
        return (
            ast.unparse(ast.parse(left, mode="eval")).strip()
            == ast.unparse(ast.parse(right, mode="eval")).strip()
        )
    except SyntaxError:
        return False


@dataclass(frozen=True)
class ProcessingStatusCall:
    path: str
    function_or_method: str
    line: int
    conversation_id_expression: str | None
    status_expression: str | None
    sse_message_id_expression: str | None
    client_request_id_expression: str | None
    details_expression: str | None
    delivery_expression: str | None
    emitter_kind: str
    call: ast.Call
    parents: dict[ast.AST, ast.AST]

    def matches_manifest_entry(self, entry: dict[str, Any]) -> bool:
        if self.path != entry.get("path"):
            return False
        if self.function_or_method != entry.get("function_or_method"):
            return False
        fields = (
            "conversation_id_expression",
            "status_expression",
            "sse_message_id_expression",
            "client_request_id_expression",
            "details_expression",
            "delivery_expression",
        )
        return all(
            _expr_equal(getattr(self, field), entry.get(field)) for field in fields
        )


def _production_files() -> list[Path]:
    files: list[Path] = []
    for root in PRODUCTION_ROOTS:
        files.extend((ROOT / root).rglob("*.py"))
    return sorted(set(files))


def _discover_calls() -> list[ProcessingStatusCall]:
    calls: list[ProcessingStatusCall] = []
    for path in _production_files():
        rel_path = path.relative_to(ROOT).as_posix()
        tree = ast.parse(path.read_text(), filename=rel_path)
        parents = _build_parents(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if isinstance(node.func, ast.Name):
                call_name = node.func.id
            elif isinstance(node.func, ast.Attribute):
                call_name = node.func.attr
            else:
                continue
            if call_name == "send_processing_status":
                conversation_id_expression = _unparse(
                    _arg_or_kw(node, 0, "conversation_id")
                )
                status_expression = _unparse(_arg_or_kw(node, 1, "status"))
                sse_message_id_expression = _unparse(_arg_or_kw(node, 2, "message_id"))
                client_request_id_expression = _unparse(
                    _keyword(node, "client_request_id")
                )
                details_expression = _unparse(_keyword(node, "details"))
                delivery_expression = (
                    _unparse(node.func.value)
                    if isinstance(node.func, ast.Attribute)
                    else None
                )
                emitter_kind = "direct_transport"
                if (
                    rel_path == "conversation/runtime.py"
                    and _enclosing_function(node, parents)
                    == "ConversationRuntime._emit_processing_status_event"
                ):
                    status_expression = "status"
                    client_request_id_expression = "client_request_id"
                    details_expression = "details"
            elif (
                rel_path.startswith("execution/")
                and call_name in EXECUTION_STATUS_HELPERS
            ):
                conversation_id_expression = _unparse(
                    _arg_or_kw(node, 0, "conversation_id")
                )
                status_expression = _unparse(_arg_or_kw(node, 1, "status"))
                sse_message_id_expression = _unparse(_arg_or_kw(node, 2, "message_id"))
                client_request_id_expression = _unparse(
                    _keyword(node, "client_request_id")
                )
                details_expression = _unparse(_keyword(node, "details"))
                delivery_expression = _unparse(_keyword(node, "event_publisher"))
                emitter_kind = call_name
            else:
                continue
            calls.append(
                ProcessingStatusCall(
                    path=rel_path,
                    function_or_method=_enclosing_function(node, parents),
                    line=node.lineno,
                    conversation_id_expression=conversation_id_expression,
                    status_expression=status_expression,
                    sse_message_id_expression=sse_message_id_expression,
                    client_request_id_expression=client_request_id_expression,
                    details_expression=details_expression,
                    delivery_expression=delivery_expression,
                    emitter_kind=emitter_kind,
                    call=node,
                    parents=parents,
                )
            )
    return sorted(calls, key=lambda c: (c.path, c.line))


def _load_manifest() -> list[dict[str, Any]]:
    return json.loads(MANIFEST.read_text())


def _prior_statements(item: ProcessingStatusCall) -> list[ast.stmt]:
    body, index = _statement_context(item.call, item.parents)
    return body[:index]


def _find_prior_awaited_helper(
    item: ProcessingStatusCall,
    helper_name: str,
) -> ast.Call | None:
    for stmt in reversed(_prior_statements(item)):
        call = _direct_awaited_call(stmt, name=helper_name)
        if call is not None:
            return call
    return None


def _assert_lifecycle_helper_matches(
    item: ProcessingStatusCall,
    entry: dict[str, Any],
) -> None:
    if item.emitter_kind in EXECUTION_STATUS_HELPERS:
        for retired in ("record_lifecycle", "run_lifecycle", "run_event_enabled"):
            assert _keyword(item.call, retired) is None, (
                f"{entry['call_id']} passes retired {retired}"
            )
        assert _expr_equal(
            _unparse(_keyword(item.call, "lifecycle_message_id")),
            entry["lifecycle_message_id_expression"],
        )
        assert _expr_equal(
            _unparse(_keyword(item.call, "event_publisher")),
            entry["delivery_expression"],
        )
        return

    raise AssertionError(
        f"{entry['call_id']} emits processing status outside the execution helper"
    )


def _assert_no_prior_lifecycle_work(item: ProcessingStatusCall, call_id: str) -> None:
    helper = _find_prior_awaited_helper(item, "record_and_maybe_emit_run_event")
    run_event_emit = _find_prior_awaited_helper(item, "emit_run_event_payload")
    assert helper is None, f"{call_id} is transport-only but has lifecycle helper"
    assert run_event_emit is None, f"{call_id} is transport-only but has run_event emit"


def test_production_processing_status_callers_are_manifest_covered() -> None:
    manifest = _load_manifest()
    discovered = _discover_calls()

    missing_ids = [
        entry.get("call_id") for entry in manifest if not entry.get("call_id")
    ]
    assert not missing_ids, "Every manifest entry must have a stable call_id"

    matched_call_ids: set[int] = set()
    errors: list[str] = []

    for entry in manifest:
        if entry.get("call_id") in OBSOLETE_CALL_IDS:
            continue
        matches = [
            call
            for call in discovered
            if id(call) not in matched_call_ids and call.matches_manifest_entry(entry)
        ]
        if not matches:
            errors.append(f"{entry['call_id']}: no matching production call found")
            continue
        if len(matches) > 1:
            exact_line = [call for call in matches if call.line == entry.get("line")]
            matches = exact_line or matches
        if len(matches) != 1:
            errors.append(
                f"{entry['call_id']}: ambiguous production call match "
                f"{[(call.path, call.line) for call in matches]}"
            )
            continue

        call = matches[0]
        matched_call_ids.add(id(call))
        recording_kind = entry.get("recording_kind")
        if entry.get("requires_recording"):
            if recording_kind != "record_processing_status":
                errors.append(
                    f"{entry['call_id']}: invalid recording_kind for lifecycle call"
                )
                continue
            try:
                _assert_lifecycle_helper_matches(call, entry)
            except AssertionError as exc:
                errors.append(str(exc))
        elif recording_kind == "transport_only":
            if not entry.get("transport_only_reason"):
                errors.append(
                    f"{entry['call_id']}: transport-only entry needs a reason"
                )
                continue
            try:
                _assert_no_prior_lifecycle_work(call, entry["call_id"])
            except AssertionError as exc:
                errors.append(str(exc))
        else:
            errors.append(
                f"{entry['call_id']}: unknown recording_kind {recording_kind!r}"
            )

    unlisted = [call for call in discovered if id(call) not in matched_call_ids]
    if unlisted:
        errors.append(
            "Unlisted production send_processing_status calls:\n"
            + "\n".join(
                f"- {call.path}:{call.line} {call.function_or_method} "
                f"{call.delivery_expression}.send_processing_status("
                f"{call.conversation_id_expression}, {call.status_expression}, "
                f"{call.sse_message_id_expression})"
                for call in unlisted
            )
        )

    assert not errors, "\n\n".join(errors)


def test_lifecycle_helper_must_be_direct_prior_sibling_statement() -> None:
    source = """
async def send(flag):
    if flag:
        await record_and_maybe_emit_run_event("room", "completed", "msg", event_publisher=event_publisher)
    await sse.send_processing_status("room", "completed", "msg")
"""
    tree = ast.parse(source)
    parents = _build_parents(tree)
    send_call = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "send_processing_status"
    )
    item = ProcessingStatusCall(
        path="example.py",
        function_or_method="send",
        line=send_call.lineno,
        conversation_id_expression=_unparse(
            _arg_or_kw(send_call, 0, "conversation_id")
        ),
        status_expression=_unparse(_arg_or_kw(send_call, 1, "status")),
        sse_message_id_expression=_unparse(_arg_or_kw(send_call, 2, "message_id")),
        client_request_id_expression=None,
        details_expression=None,
        delivery_expression=_unparse(send_call.func.value),
        emitter_kind="direct_transport",
        call=send_call,
        parents=parents,
    )

    assert _find_prior_awaited_helper(item, "record_and_maybe_emit_run_event") is None


def test_manifest_call_ids_do_not_encode_line_numbers() -> None:
    manifest = _load_manifest()
    line_suffixed = [
        entry["call_id"]
        for entry in manifest
        if entry.get("call_id", "").rsplit(".", 1)[-1].isdigit()
    ]
    assert not line_suffixed


def test_manifest_paths_do_not_reference_deleted_packages() -> None:
    manifest = _load_manifest()
    deleted_paths = [
        entry["path"]
        for entry in manifest
        if any(
            str(entry.get("path", "")).startswith(prefix)
            for prefix in DELETED_PACKAGE_PATH_PREFIXES
        )
    ]

    assert not deleted_paths
