import ast
import inspect
import json
import typing
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Any, Protocol, get_args, get_origin, get_type_hints
from unittest.mock import MagicMock

import pytest
from fastapi import Depends, FastAPI
from fastapi.routing import APIRoute

from common.dto.base import FrozenDTO
from common.protocols import JsonValue

FORBIDDEN_API_IMPORT_PREFIXES = (
    "database",
    "motor",
    "modules",
    "pymongo",
    "services",
    "delivery",
    "execution",
    "hub_runtime_bridge",
    "agent.repository",
    "conversation.repository",
)


def _imported_module(node: ast.AST) -> str | None:
    if isinstance(node, ast.Import):
        return None
    if isinstance(node, ast.ImportFrom):
        return node.module
    return None


def _import_names(node: ast.AST) -> list[tuple[str, str]]:
    if isinstance(node, ast.Import):
        return [(alias.name, alias.name) for alias in node.names]
    if isinstance(node, ast.ImportFrom) and node.module is not None:
        return [(f"{node.module}.{alias.name}", node.module) for alias in node.names]
    return []


def _is_forbidden(module: str) -> bool:
    return any(
        module == prefix or module.startswith(f"{prefix}.")
        for prefix in FORBIDDEN_API_IMPORT_PREFIXES
    )


def _annotation_has_broad_shape(annotation: ast.AST | None) -> bool:
    if annotation is None:
        return False
    for node in ast.walk(annotation):
        if isinstance(node, ast.Name) and node.id == "Any":
            return True
        if isinstance(node, ast.Name) and node.id == "object":
            return True
        if isinstance(node, ast.Attribute) and node.attr == "Any":
            return True
        if isinstance(node, ast.Constant) and node.value is Ellipsis:
            return True
    return False


def _annotation_contains_broad_object(annotation) -> bool:
    if annotation is inspect.Signature.empty:
        return False
    if annotation is object:
        return True
    text = str(annotation)
    return (
        " object" in text
        or "[str, object]" in text
        or "| object" in text
        or "typing.Any" in text
    )


def _gateway_python_files() -> list[Path]:
    return sorted(Path("api_gateway/routes").glob("*.py"))


def _api_import_violations() -> list[str]:
    violations: list[str] = []
    for path in _gateway_python_files():
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Import | ast.ImportFrom):
                continue
            for imported_name, module in _import_names(node):
                if _is_forbidden(module):
                    violations.append(f"{path}:{node.lineno}: {imported_name}")
    return violations


def test_api_gateway_modules_are_thin_route_adapters():
    violations = _api_import_violations()

    assert not violations, "Forbidden API imports:\n" + "\n".join(violations)


def test_api_gateway_routes_do_not_import_other_routes_for_helpers():
    violations: list[str] = []
    for path in sorted(Path("api_gateway/routes").glob("*.py")):
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom) or node.module is None:
                continue
            if node.module.startswith("api_gateway.routes."):
                violations.append(f"{path}:{node.lineno}: {node.module}")

    assert not violations, (
        "API Gateway routes import other route modules:\n" + "\n".join(violations)
    )


def test_api_gateway_bindings_do_not_expose_concrete_store_or_service_names():
    forbidden_names = {
        "mongodb",
        "mongo",
        "s3_service",
        "storage_service",
        "openai_service",
    }
    violations: list[str] = []

    for path in _gateway_python_files():
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in tree.body:
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                if node.target.id in forbidden_names:
                    violations.append(f"{path}:{node.lineno}: {node.target.id}")
            if isinstance(node, ast.FunctionDef) and node.name.startswith("bind_"):
                for arg in (*node.args.args, *node.args.kwonlyargs):
                    if arg.arg in forbidden_names:
                        violations.append(
                            f"{path}:{node.lineno}: {node.name}.{arg.arg}"
                        )

    assert not violations, (
        "API bindings expose concrete dependency names:\n" + "\n".join(violations)
    )


def test_api_bindings_do_not_use_any_typed_dependency_seams():
    violations: list[str] = []
    paths = _gateway_python_files()

    for path in sorted(paths):
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in tree.body:
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                if _annotation_has_broad_shape(node.annotation):
                    violations.append(f"{path}:{node.lineno}: {node.target.id}")
            if isinstance(node, ast.FunctionDef) and node.name.startswith("bind_"):
                for arg in (*node.args.args, *node.args.kwonlyargs):
                    if _annotation_has_broad_shape(arg.annotation):
                        violations.append(
                            f"{path}:{node.lineno}: {node.name}.{arg.arg}"
                        )
            if isinstance(node, ast.FunctionDef) and node.name.startswith("get_"):
                if _annotation_has_broad_shape(node.returns):
                    violations.append(f"{path}:{node.lineno}: {node.name}.return")
            if isinstance(node, ast.AsyncFunctionDef):
                for arg in (*node.args.args, *node.args.kwonlyargs):
                    if _annotation_has_broad_shape(arg.annotation):
                        default = None
                        arg_names = [item.arg for item in node.args.args]
                        if arg.arg in arg_names:
                            index = arg_names.index(arg.arg)
                            default_index = index - (
                                len(arg_names) - len(node.args.defaults)
                            )
                            if default_index >= 0:
                                default = node.args.defaults[default_index]
                        if isinstance(default, ast.Call) and ast.unparse(
                            default.func
                        ).endswith("Depends"):
                            violations.append(
                                f"{path}:{node.lineno}: {node.name}.{arg.arg}"
                            )

    assert not violations, (
        "API bindings still use Any for dependency seams:\n" + "\n".join(violations)
    )


def test_live_routes_do_not_duplicate_clerk_auth_dependency():
    from api_gateway.owner_session import get_current_user
    from main import app

    violations: list[str] = []
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        auth_dependencies = [
            dependency.call
            for dependency in route.dependant.dependencies
            if dependency.call is get_current_user
        ]
        if len(auth_dependencies) > 1:
            methods = ",".join(
                sorted(
                    method
                    for method in route.methods
                    if method not in {"HEAD", "OPTIONS"}
                )
            )
            violations.append(f"{methods} {route.path} {route.name}")

    assert not violations, "Routes duplicate Clerk auth dependency:\n" + "\n".join(
        violations
    )


def test_streaming_routes_set_the_sse_media_type_and_headers():
    from main import app

    expected = {
        "stream_room_messages": {
            "media_type": "text/event-stream",
            "headers": [
                "Cache-Control",
                "Connection",
                "Content-Type",
                "X-Accel-Buffering",
            ],
        },
    }

    for name, streaming in expected.items():
        route = next(
            route
            for route in app.routes
            if isinstance(route, APIRoute) and route.name == name
        )
        source = inspect.getsource(route.endpoint)
        assert "StreamingResponse" in source
        assert f'media_type="{streaming["media_type"]}"' in source
        for header in streaming["headers"]:
            assert f'"{header}"' in source


def test_route_owner_protocols_match_handler_calls():
    from agent.protocols import (
        AgentCapabilityIssueStore,
        AgentCatalog,
        AgentGroupStore,
        AgentInspection,
        AgentNetworkAccess,
    )
    from client.protocols import ClientRegistry
    from common.protocols import (
        AgentRegistry,
        HealthCheck,
        RoomRouteReader,
        SSEStateReader,
    )
    from policy.protocols import RuleRegistry

    expected_by_protocol = {
        AgentCapabilityIssueStore: {
            "get_issue_by_id",
            "get_issues_for_agent",
            "resolve_all_for_agent",
            "resolve_issue",
        },
        AgentCatalog: {
            "delete",
            "get_visible",
            "list_for_provider",
            "list_visible",
            "register",
            "resolve_card",
        },
        AgentRegistry: {
            "get_agent",
        },
        AgentInspection: {
            "inspect_a2a_connection",
            "inspect_agent_card",
        },
        AgentGroupStore: {
            "add_agent_group",
            "delete_agent_group",
            "get_agent_group_by_id",
            "get_agent_groups_by_owner",
            "update_agent_group",
        },
        AgentNetworkAccess: {
            "discover",
            "get_profile",
            "list_groups",
            "resolve_target",
            "search",
        },
        ClientRegistry: {
            "create",
            "list_clients",
            "rename",
            "revoke",
            "rotate",
        },
        RuleRegistry: {"create", "delete", "list_rules", "reorder", "update"},
        RoomRouteReader: {"get_room_by_room_id"},
        SSEStateReader: {
            "get_room_by_room_id",
            "get_room_user_message_by_message_id",
        },
        HealthCheck: {"check"},
    }

    missing: list[str] = []
    for protocol, expected_methods in expected_by_protocol.items():
        protocol_methods = {
            name
            for base in protocol.__mro__
            for name, value in base.__dict__.items()
            if callable(value)
            and (
                not name.startswith("_")
                or name in {"__call__", "_mask_sensitive_information"}
            )
        }
        absent = sorted(expected_methods - protocol_methods)
        if absent:
            missing.append(f"{protocol.__name__}: {absent}")

    assert not missing, "Route owner protocol methods missing:\n" + "\n".join(missing)


def test_route_bound_adapters_satisfy_protocols():
    from agent.catalog import AgentCatalogService
    from agent.protocols import AgentCatalog
    from chat.protocols import ChatRooms
    from chat.service import ChatService

    assert isinstance(
        AgentCatalogService(facade=object(), liveness_checker=object()),
        AgentCatalog,
    )
    assert isinstance(ChatService(), ChatRooms)


def test_agent_routes_expose_typed_dependency_providers():
    import inspect
    from typing import get_type_hints

    from agent.protocols import (
        AgentCapabilityIssueStore,
        AgentCatalog,
    )
    from api_gateway.routes import agent_routes as agent
    from common.protocols import AgentRegistry

    provider_expectations = {
        agent.get_agent_catalog: AgentCatalog,
        agent.get_agent_service: AgentRegistry,
        agent.get_capability_issue_service: AgentCapabilityIssueStore,
    }
    for provider, expected_type in provider_expectations.items():
        assert get_type_hints(provider)["return"] is expected_type

    route_expectations = {
        agent.register_agent: {"catalog": AgentCatalog},
        agent.get_agent_by_provider: {"catalog": AgentCatalog},
        agent.delete_agent: {"catalog": AgentCatalog},
        agent.get_capability_issues: {
            "agent_lookup": AgentRegistry,
            "issue_store": AgentCapabilityIssueStore,
        },
        agent.resolve_all_capability_issues: {
            "agent_lookup": AgentRegistry,
            "issue_store": AgentCapabilityIssueStore,
        },
        agent.resolve_capability_issue: {
            "agent_lookup": AgentRegistry,
            "issue_store": AgentCapabilityIssueStore,
        },
        agent.get_agent_card_from_url: {"catalog": AgentCatalog},
        agent.get_agent: {"catalog": AgentCatalog},
        agent.get_agent_list: {"catalog": AgentCatalog},
    }
    missing: list[str] = []
    for handler, expected_params in route_expectations.items():
        hints = get_type_hints(handler)
        signature = inspect.signature(handler)
        for param_name, expected_type in expected_params.items():
            if param_name not in signature.parameters:
                missing.append(f"{handler.__name__}.{param_name}")
            elif hints.get(param_name) is not expected_type:
                missing.append(
                    f"{handler.__name__}.{param_name}: {hints.get(param_name)}"
                )

    assert not missing, "Agent routes hide route owner dependencies:\n" + "\n".join(
        missing
    )


def test_file_upload_route_uses_room_ownership_reader_protocol():
    import inspect
    from typing import get_type_hints

    from api_gateway import dependencies as gateway_deps
    from api_gateway.routes import files_routes as files
    from common.protocols import FileStorage, RoomOwnershipReader, RoomRouteReader

    storage_provider_hints = get_type_hints(gateway_deps.get_file_storage)
    room_ownership_provider_hints = get_type_hints(
        gateway_deps.get_room_ownership_reader
    )
    route_hints = get_type_hints(files.upload_file)

    assert storage_provider_hints["return"] is FileStorage
    assert room_ownership_provider_hints["return"] is RoomOwnershipReader
    assert route_hints["storage"] is FileStorage
    assert route_hints["room_ownership"] is RoomOwnershipReader
    # The chat write guard reads the container's owner_product.
    assert route_hints["store"] is RoomRouteReader
    assert "room_ownership" in inspect.signature(files.upload_file).parameters


BARE_CONTAINERS = {dict, list, set, tuple, Mapping, Sequence, Iterable}


def _protocols_in(annotation) -> set[type]:
    if getattr(annotation, "_is_protocol", False):
        return {annotation}
    return {found for arg in get_args(annotation) for found in _protocols_in(arg)}


def _route_calls(dependant):
    yield dependant.call
    for dependency in dependant.dependencies:
        yield from _route_calls(dependency)


def _route_protocols(app: FastAPI) -> set[type]:
    """Every Protocol in the signature of a route or of one of its dependencies."""
    return {
        protocol
        for route in app.routes
        if isinstance(route, APIRoute)
        for call in _route_calls(route.dependant)
        for hint in get_type_hints(
            call if inspect.isroutine(call) else type(call).__call__
        ).values()
        for protocol in _protocols_in(hint)
    }


def _annotation_is_broad(annotation, seen: set[object]) -> bool:
    if annotation in seen:
        return False
    seen.add(annotation)
    if annotation in {Any, object, inspect.Signature.empty, *BARE_CONTAINERS}:
        return True
    # A bare ``typing.List`` has an origin and no ``__args__``; ``tuple[()]`` has both.
    if get_origin(annotation) in BARE_CONTAINERS and not hasattr(
        annotation, "__args__"
    ):
        return True
    if get_origin(annotation) is None and inspect.isclass(annotation):
        if issubclass(annotation, FrozenDTO):
            return any(
                _annotation_is_broad(field.annotation, seen)
                for field in annotation.model_fields.values()
            )
        if is_dataclass(annotation):
            hints = get_type_hints(annotation)
            return any(
                _annotation_is_broad(hints[field.name], seen)
                for field in fields(annotation)
            )
        return False
    return any(_annotation_is_broad(arg, seen) for arg in get_args(annotation))


def _broad_shapes(protocol: type) -> list[str]:
    """The parameters and returns of a Protocol that have no specific type."""
    found: list[str] = []
    for name, member in protocol.__dict__.items():
        if name.startswith("_") or not callable(member):
            continue
        hints = get_type_hints(member)
        signature = inspect.signature(member)
        label = f"{protocol.__name__}.{name}"
        if _annotation_is_broad(
            hints.get("return", signature.return_annotation), set()
        ):
            found.append(f"{label}.return")
        for parameter in signature.parameters.values():
            if parameter.name == "self":
                continue
            wildcard = parameter.kind in {
                inspect.Parameter.VAR_POSITIONAL,
                inspect.Parameter.VAR_KEYWORD,
            }
            annotation = hints.get(parameter.name, parameter.annotation)
            if wildcard or _annotation_is_broad(annotation, set()):
                found.append(f"{label}.{parameter.name}")
    return found


def test_route_protocols_have_no_broad_or_wildcard_shapes():
    from main import app

    protocols = _route_protocols(app)
    violations = [shape for p in protocols for shape in _broad_shapes(p)]

    assert protocols
    assert not violations, "Route protocols expose broad shapes:\n" + "\n".join(
        sorted(violations)
    )


class _BroadDTO(FrozenDTO):
    payload: dict[str, Any]


@dataclass
class _BroadDataclass:
    payload: list[Any]


class _BroadPort(Protocol):
    def bare(self, rows: list) -> None: ...

    def nested(self, rows: list[dict[str, Any]]) -> _BroadDTO: ...

    def data(self) -> _BroadDataclass | None: ...

    def wildcard(self, **options: str) -> None: ...

    def untyped(self, value): ...

    def specific(self, rows: dict[str, JsonValue]) -> list[str]: ...


class _NestedPort(Protocol):
    def anything(self) -> object: ...


def _get_nested_port() -> _NestedPort: ...


def _get_broad_port(
    nested: Annotated[_NestedPort, Depends(_get_nested_port)],
) -> _BroadPort: ...


@pytest.mark.parametrize("name", ["Dict", "List", "Mapping", "Tuple"])
def test_a_bare_typing_alias_is_broad(name):
    assert _annotation_is_broad(getattr(typing, name), set())


def test_an_empty_tuple_type_is_specific():
    assert not _annotation_is_broad(tuple[()], set())


def test_the_broad_shape_check_catches_a_broad_route_protocol():
    app = FastAPI()

    @app.get("/broad")
    async def broad(
        port: Annotated[_BroadPort | None, Depends(_get_broad_port)],
    ) -> None: ...

    assert _route_protocols(app) == {_BroadPort, _NestedPort}
    assert _broad_shapes(_NestedPort) == ["_NestedPort.anything.return"]
    assert _broad_shapes(_BroadPort) == [
        "_BroadPort.bare.rows",
        "_BroadPort.nested.return",
        "_BroadPort.nested.rows",
        "_BroadPort.data.return",
        "_BroadPort.wildcard.options",
        "_BroadPort.untyped.return",
        "_BroadPort.untyped.value",
    ]


@pytest.mark.asyncio
async def test_health_check_service_fails_closed_when_index_state_is_missing():
    from common.health_check import RuntimeHealthCheck

    compute_health_status = MagicMock(
        return_value={"body": {"status": "degraded"}, "status_code": 503}
    )
    service = RuntimeHealthCheck(compute_health_status=compute_health_status)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))

    response = await service.check(request)

    assert response.status_code == 503
    kwargs = compute_health_status.call_args.kwargs
    assert kwargs["agent_search_index_ready"] is False
    assert "eventing_connected" not in kwargs
    assert "memory_search_index_ready" not in kwargs


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("index_ready", "status", "status_code"),
    [(True, "ok", 200), (False, "degraded", 503)],
)
async def test_health_depends_on_the_agent_search_index(
    index_ready, status, status_code
):
    from main import health_check_service

    state = SimpleNamespace(agent_search_index_ready=index_ready)

    response = await health_check_service.check(
        SimpleNamespace(app=SimpleNamespace(state=state))
    )

    assert response.status_code == status_code
    # A release has the Redis fields; Hybro uses no Redis.
    assert json.loads(response.body) == {
        "status": status,
        "delivery_pubsub_connected": False,
        "delivery_kv_connected": False,
        "redis_runtime_connected": False,
        "redis_expected": False,
        "broker_connected": False,
        "broker_expected": False,
        "redis_service_connected": False,
        "agent_search_index_ready": index_ready,
    }


def test_route_protocol_surfaces_are_specific():
    from agent.protocols import AgentGroupStore, AgentInspection
    from common.protocols import (
        RoomRouteReader,
        SSEStateReader,
    )

    for protocol in (
        AgentInspection,
        AgentGroupStore,
        RoomRouteReader,
        SSEStateReader,
    ):
        for name, value in protocol.__dict__.items():
            if not callable(value) or name.startswith("_"):
                continue
            params = inspect.signature(value).parameters
            assert not any(
                parameter.kind
                in {
                    inspect.Parameter.VAR_POSITIONAL,
                    inspect.Parameter.VAR_KEYWORD,
                }
                for parameter in params.values()
            ), f"{protocol.__name__}.{name} uses wildcard parameters"


def test_route_owner_protocols_do_not_expose_any_annotations():
    from typing import Any

    from agent.protocols import AgentGroupStore
    from common.protocols import RoomRouteReader, SSEStateReader

    protocols = (
        RoomRouteReader,
        SSEStateReader,
        AgentGroupStore,
    )
    violations: list[str] = []

    for protocol in protocols:
        for name, value in protocol.__dict__.items():
            if not callable(value) or name.startswith("_"):
                continue
            signature = inspect.signature(value)
            if signature.return_annotation in {Any, object}:
                violations.append(f"{protocol.__name__}.{name} return")
            for parameter in signature.parameters.values():
                if parameter.annotation in {Any, object}:
                    violations.append(f"{protocol.__name__}.{name}.{parameter.name}")

    assert not violations, (
        "Route owner protocols expose broad annotations:\n" + "\n".join(violations)
    )


def test_route_protocols_do_not_expose_broad_annotations():
    import agent.protocols as agent_protocols
    import chat.protocols as room_protocols
    from agent.protocols import AgentGroupStore
    from common.protocols import (
        HealthCheck,
        RoomRouteReader,
        SSEStateReader,
    )

    protocols = [
        getattr(module, name)
        for module in (agent_protocols, room_protocols)
        for name in module.__all__
        if isinstance(getattr(module, name, None), type)
    ]
    protocols.extend([RoomRouteReader, SSEStateReader])
    protocols.append(AgentGroupStore)
    protocols.append(HealthCheck)
    violations: list[str] = []

    for protocol in protocols:
        for name, value in protocol.__dict__.items():
            if not callable(value) or name.startswith("_"):
                continue
            signature = inspect.signature(value)
            if signature.return_annotation is inspect.Signature.empty:
                violations.append(f"{protocol.__name__}.{name} return")
            elif _annotation_contains_broad_object(signature.return_annotation):
                violations.append(f"{protocol.__name__}.{name} return")
            for parameter in signature.parameters.values():
                if parameter.name == "self":
                    continue
                if parameter.annotation is inspect.Signature.empty:
                    violations.append(f"{protocol.__name__}.{name}.{parameter.name}")
                elif _annotation_contains_broad_object(parameter.annotation):
                    violations.append(f"{protocol.__name__}.{name}.{parameter.name}")

    assert not violations, "Route protocols expose broad shapes:\n" + "\n".join(
        violations
    )


def test_platform_route_protocols_do_not_expose_any_or_wildcard_params():
    from typing import Any

    from common.protocols import FileStorage

    violations: list[str] = []
    for name, value in FileStorage.__dict__.items():
        if not callable(value) or name.startswith("_"):
            continue
        signature = inspect.signature(value)
        if signature.return_annotation in {Any, inspect.Signature.empty}:
            violations.append(f"FileStorage.{name} return")
        for parameter in signature.parameters.values():
            if parameter.kind in {
                inspect.Parameter.VAR_POSITIONAL,
                inspect.Parameter.VAR_KEYWORD,
            }:
                violations.append(f"FileStorage.{name}.{parameter.name}")
            if parameter.annotation is Any:
                violations.append(f"FileStorage.{name}.{parameter.name}")

    assert not violations, (
        "Platform route protocols expose broad shapes:\n" + "\n".join(violations)
    )


def test_route_protocols_have_single_runtime_marker():
    for path in (
        Path("agent/protocols.py"),
        Path("chat/protocols.py"),
    ):
        source = path.read_text()
        assert "@runtime_checkable\n@runtime_checkable" not in source


def test_inspection_protocol_uses_route_contract_types():
    from typing import get_type_hints

    from agent.protocols import AgentInspection
    from models.request import InspectionCenterRequest
    from models.response import InspectionCenterResponse

    inspect_card = get_type_hints(AgentInspection.inspect_agent_card)
    inspect_connection = get_type_hints(AgentInspection.inspect_a2a_connection)

    assert inspect_card["request"] is InspectionCenterRequest
    assert inspect_card["return"] is InspectionCenterResponse
    assert inspect_connection["request"] is InspectionCenterRequest
    assert inspect_connection["return"] is InspectionCenterResponse
