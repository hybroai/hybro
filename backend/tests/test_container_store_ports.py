"""Container binds module-owned stores through focused ports."""

import ast
import builtins
import re
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path


def test_protocol_import_tolerates_json_log_format_without_creating_log_file(
    tmp_path,
):
    legacy_log_path = tmp_path / "legacy-app.log"
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            ("from common.protocols import MongoDAL; print(MongoDAL.__name__)"),
        ],
        check=False,
        capture_output=True,
        env={"LOG_FORMAT": "json", "LOG_PATH": str(legacy_log_path)},
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert "MongoDAL" in result.stdout
    assert not legacy_log_path.exists()


def _dotted_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted_name(node.value)
        if parent:
            return f"{parent}.{node.attr}"
    return None


def _references_name(node: ast.AST, name: str) -> bool:
    return any(
        isinstance(child, ast.Name) and child.id == name for child in ast.walk(node)
    )


def test_container_builds_module_owned_stores_directly():
    source = Path("container.py").read_text()

    for constructor in (
        "AgentRuntimeStore(",
        "ConversationMessageStore(",
        "ConversationRoomStore(",
        "ClientRequestIdStore(",
        "MongoEventLog(",
        "MongoAgentCallRepository(",
        "MongoSessionRepository(",
        "MongoStepRepository(",
    ):
        assert constructor in source, constructor
    assert not re.search(r"\bruntime_store\.", source)
    assert "create_app_" + "shell_repository_store" not in source


def test_main_keeps_broad_repository_store_only_for_documented_compatibility_points():
    tree = ast.parse(Path("main.py").read_text())
    allowed_broad_calls: set[str] = set()
    broad_calls: list[str] = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        call_name = _dotted_name(node.func) or "<unknown>"
        call_refs_broad_store = any(
            _references_name(arg, "repository_store") for arg in node.args
        ) or any(
            keyword.value is not None
            and _references_name(keyword.value, "repository_store")
            for keyword in node.keywords
        )
        if call_refs_broad_store and call_name not in allowed_broad_calls:
            broad_calls.append(f"{call_name}:{node.lineno}")

    assert broad_calls == []


def _simple_namespace_keywords(tree: ast.AST, assignment_name: str) -> set[str]:
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        if not any(
            isinstance(target, ast.Name) and target.id == assignment_name
            for target in node.targets
        ):
            continue
        if not isinstance(node.value, ast.Call):
            continue
        if _dotted_name(node.value.func) != "SimpleNamespace":
            continue
        return {keyword.arg for keyword in node.value.keywords if keyword.arg}
    return set()


def test_container_binds_room_runtime_to_focused_room_store_adapter():
    tree = ast.parse(Path("container.py").read_text())
    bound_store_name = None

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if _dotted_name(node.func) != "conversation_runtime.bind_store":
            continue
        assert len(node.args) == 1
        assert isinstance(node.args[0], ast.Name)
        bound_store_name = node.args[0].id

    assert bound_store_name == "room_runtime_store"
    assert _simple_namespace_keywords(tree, "room_runtime_store") == {
        "add_room_agent_message",
        "get_room_by_room_id",
        "get_room_user_message_by_message_id",
    }


ROOM_CHAT = ("chat", "conversation", "delivery", "room_files")
# The functions of container.py that build a Room chat module.
ROOM_CHAT_FACTORIES = {
    "create_delivery_deps",
    "create_delivery_facade",
    "create_file_storage",
    "create_room_deps",
}


# From the core come only ``llm_gateway``'s provider for the model
# (``llm_provider`` and ``app.state.llm_turn_gateway``) and the text of the
# managed client's own token (``chat_orchestrator_token``), as any client gets.
ROOM_CHAT_HANDOVERS = {
    "ContextCompiler",
    "DEFAULT_ORCHESTRATOR_ORIGIN",
    "E.RESYNC_SNAPSHOT_BUILD_FAILED",
    "GatewayModelRuntime",
    "LocalFileContentStore",
    "MongoRoomEpochStore",
    "ROOM_EPOCHS_COLLECTION",
    "RoomMongoRepository",
    "RoomQuoteMongoRepository",
    "RoomTimelineProjector",
    "StoredHITLRequestReader",
    "UserAttachment",
    "UserMessageCommitService",
    "_MAX_ATTACHMENT_TEXT_CHARS",
    "_MAX_TEXT_BYTES",
    "_delivery_config",
    "_delivery_deps.event_publisher",
    "_delivery_facade",
    "_file_root",
    "_room_deps.chat_facade",
    "_room_deps.message_repository",
    "_room_deps.room_repository",
    "_room_deps.room_repository.delete_room_in_deletion",
    "_room_event_store",
    "_room_event_store.latest_seq",
    "_room_facade",
    "_room_facade.cleanup_room_owned_data",
    "_room_facade.delete_room",
    "_room_facade.ensure_user_message_id",
    "_room_facade.get_messages_by_ids",
    "_room_facade.get_room",
    "_room_facade.get_room_owner",
    "_room_facade.get_user_message_by_idempotency_key",
    "_room_facade.persist_user_message",
    "_room_snapshot_service.snapshot",
    "app.state.canonical_agent_call_detail_reader",
    "app.state.chat_orchestrator.resolve_members",
    "app.state.llm_turn_gateway",
    "app.state.orchestrator_origin",
    "attachment_projection.ensure_projection",
    "canonical_processing_status_adapter",
    "chat_orchestrator.delete_room_state",
    "chat_orchestrator_token",
    "chat_profiles",
    "chat_room_state_owner",
    "client_request_id_store",
    "content_url_prefix",
    "conversation_runtime",
    "conversation_runtime.inquiry_room_messages_by_room_id",
    "deduplicator",
    "epoch_store",
    "event_publisher",
    "execution_client_request_id_resolver",
    "facade",
    "file_dir",
    "file_storage",
    "file_storage.begin_room_deletion",
    "file_storage.claim_references",
    "file_storage.commit_references",
    "file_storage.delete_for_room",
    "file_storage.delete_room_state",
    "file_storage.get_bytes",
    "file_storage.get_for_room_file",
    "file_storage.release_references",
    "file_storage.set_deletion_phase",
    "file_storage.wait_for_room_writes",
    "file_storage.write_lease",
    "llm_provider",
    "logger.emit",
    "max_upload_bytes",
    "message_repository",
    "message_store",
    "message_store.add_room_agent_message",
    "message_store.get_room_user_message_by_message_id",
    "metrics",
    "model_registry",
    "mongo",
    "mongo_dal",
    "mongo_dal.collection",
    "mongo_dal.collection('hitl_requests')",
    "mongo_dal.collection('room_agent_messages')",
    "mongo_dal.collection('room_user_messages')",
    "public_secret_values_getter",
    "quote_repository",
    "repository",
    "require_room_epoch_store",
    "resolved_config",
    "resolved_id_factory",
    "resolved_instance_id",
    "resolved_now",
    "resolved_task_runner",
    "room_agent_messages_collection",
    "room_deletion",
    "room_events",
    "room_files_collection",
    "room_lifecycle",
    "room_messages_collection",
    "room_seq_reader",
    "room_store.get_room_by_room_id",
    "runtime.settings",
    "runtime.settings.api_prefix",
    "runtime.settings.api_prefix.rstrip",
    "runtime.settings.approval_deadline_hours",
    "runtime.settings.hybro_file_dir",
    "runtime.settings.orchestrator_worker_interval_seconds",
    "runtime_instance_id",
    "snapshot_provider",
    "sse_transport",
    "utcnow",
    "uuid4",
    "values",
}


def _room_chat_names(tree: ast.AST) -> set[str]:
    return {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        and (node.module or "").split(".")[0] in ROOM_CHAT
        for alias in node.names
    }


def _own_names(function: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    own = {arg.arg for arg in function.args.args}
    for part in ast.walk(function):
        if isinstance(part, ast.Name) and isinstance(part.ctx, ast.Store):
            own.add(part.id)
        elif isinstance(part, ast.ExceptHandler) and part.name:
            own.add(part.name)
    return own


class _HandedNames:
    """The names an argument hands over. A local ``SimpleNamespace`` counts as
    its members, a local function as the names it uses, and a
    ``collection("...")`` call with its collection."""

    def __init__(self, tree: ast.Module) -> None:
        self.namespaces: dict[str, ast.Call] = {}
        self.functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                if node not in tree.body:
                    self.functions[node.name] = node
            elif (
                isinstance(node, ast.Assign)
                and isinstance(node.value, ast.Call)
                and _dotted_name(node.value.func) == "SimpleNamespace"
            ):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        self.namespaces[target.id] = node.value

    def of(self, node: ast.AST) -> set[str]:
        dotted = _dotted_name(node)
        if dotted is None:
            if self._names_a_collection(node):
                return {ast.unparse(node)}
            return self._of_all(ast.iter_child_nodes(node))
        if dotted in self.namespaces:
            return self.of(self.namespaces[dotted])
        if dotted in self.functions:
            function = self.functions[dotted]
            own = _own_names(function)
            used = self._of_all(function.body)
            return {name for name in used if name.split(".")[0] not in own}
        if dotted == "SimpleNamespace" or hasattr(builtins, dotted):
            return set()
        return {dotted}

    def _of_all(self, nodes: Iterable[ast.AST]) -> set[str]:
        return {name for node in nodes for name in self.of(node)}

    @staticmethod
    def _names_a_collection(node: ast.AST) -> bool:
        return (
            isinstance(node, ast.Call)
            and (_dotted_name(node.func) or "").endswith(".collection")
            and isinstance(node.args[0], ast.Constant)
        )


def room_chat_handovers(source: str) -> set[str]:
    """The names in the arguments of the calls that build or bind Room chat."""

    tree = ast.parse(source)
    built = _room_chat_names(tree) | ROOM_CHAT_FACTORIES
    handed = _HandedNames(tree)
    found: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        called = _dotted_name(node.func) or ""
        binds = re.search(r"\.(bind_|attach)\w*$", called) is not None
        if binds or called.split(".")[0] in built:
            for value in [*node.args, *(keyword.value for keyword in node.keywords)]:
                found |= handed.of(value)
    return found


def test_room_chat_is_handed_an_exact_list():
    """Anything new handed to Room chat is a decision: it reads the core
    through the Client API only, so no agent reader belongs here."""

    handed = room_chat_handovers(Path("container.py").read_text())
    assert handed == ROOM_CHAT_HANDOVERS


def test_the_handover_scan_sees_namespaces_and_local_functions():
    source = """
from agent import AgentFacade
from conversation import ConversationFacade

def start():
    agents = AgentFacade()
    store = SimpleNamespace(get_agent=agents.get_agent, now=utcnow)

    async def read(agent_id):
        found = await agents.names(agent_id)
        return found

    facade = ConversationFacade(repository=store, names=read, limit=5)
    facade.bind_reader(SimpleNamespace(groups=agents.groups))
    facade.bind_rooms(mongo.collection("rooms"))
    AgentFacade(secret=other)
"""

    assert room_chat_handovers(source) == {
        "agents.get_agent",
        "agents.groups",
        "agents.names",
        "mongo.collection('rooms')",
        "utcnow",
    }
