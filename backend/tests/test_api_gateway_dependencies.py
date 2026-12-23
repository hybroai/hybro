import inspect
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import Request
from fastapi.params import Depends as DependsParam


def _deps(**overrides):
    from api_gateway.dependencies import APIGatewayDeps

    values = {
        "agent_catalog": MagicMock(),
        "agent_service": MagicMock(),
        "agent_matcher": MagicMock(),
        "capability_issue_service": MagicMock(),
        "agent_group_store": MagicMock(),
        "agent_exclusion_reader": MagicMock(),
        "file_storage": MagicMock(),
        "room_ownership_reader": MagicMock(),
        "inspection_center": MagicMock(),
        "chat_rooms": MagicMock(),
        "room_store": MagicMock(),
        "agent_selection_service": MagicMock(),
        "sse_store": MagicMock(),
        "sse_transport": MagicMock(),
        "sessions": MagicMock(),
    }
    values.update(overrides)
    return APIGatewayDeps(**values)


def _request_with_state(**state_values):
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": [],
        "app": SimpleNamespace(state=SimpleNamespace(**state_values)),
    }
    return Request(scope)


PROVIDER_FIELD_NAMES = [
    ("get_agent_catalog", "agent_catalog"),
    ("get_agent_service", "agent_service"),
    ("get_capability_issue_service", "capability_issue_service"),
    ("get_agent_group_store", "agent_group_store"),
    ("get_file_storage", "file_storage"),
    ("get_room_ownership_reader", "room_ownership_reader"),
    ("get_inspection_center", "inspection_center"),
    ("get_chat_rooms", "chat_rooms"),
    ("get_room_store", "room_store"),
    ("get_agent_selection_service", "agent_selection_service"),
    ("get_sse_store", "sse_store"),
    ("get_sse_transport", "sse_transport"),
]


def test_removed_route_dependencies_are_not_exposed():
    from api_gateway import dependencies

    removed_names = {
        "get_task_store",
        "get_api_key_store",
        "get_discovery_service",
        "get_discovery_rate_limiter",
        "get_discovery_default_limit",
        "get_gateway_service",
        "get_gateway_rate_limiter",
        "get_hitl_manager",
        "get_execution_engine",
    }

    assert removed_names.isdisjoint(vars(dependencies))
    assert {
        "task_store",
        "api_key_store",
        "discovery_service",
        "discovery_rate_limiter",
        "discovery_default_limit",
        "gateway_service",
        "gateway_rate_limiter",
        "hitl_manager",
        "execution_engine",
        "session_facade",
    }.isdisjoint(inspect.signature(dependencies.APIGatewayDeps).parameters)


def test_api_gateway_deps_report_missing_required_fields():
    from api_gateway.dependencies import missing_required_deps

    deps = _deps(file_storage=None, sse_store=None)

    assert missing_required_deps(deps) == ["file_storage", "sse_store"]


def test_api_gateway_deps_require_the_agent_exclusion_reader():
    from api_gateway.dependencies import missing_required_deps

    assert missing_required_deps(_deps(agent_exclusion_reader=None)) == [
        "agent_exclusion_reader"
    ]


def test_api_gateway_deps_require_the_sessions():
    from api_gateway.dependencies import missing_required_deps

    assert missing_required_deps(_deps(sessions=None)) == ["sessions"]


def test_the_session_access_binds_the_sessions_to_the_caller():
    from api_gateway.client_token import ClientCaller, SessionOwner
    from api_gateway.dependencies import (
        get_owner_session_access,
        get_session_access,
    )
    from client.models import NO_TOKEN

    sessions = MagicMock()
    deps = _deps(sessions=sessions)
    caller = ClientCaller(client=NO_TOKEN, owner=SessionOwner("owner", "Owner"))

    access = get_session_access(caller, deps)
    owner_access = get_owner_session_access(SessionOwner("owner", "Owner"), deps)

    assert access._service is sessions
    assert access._client == NO_TOKEN
    assert owner_access._service is sessions
    # An approval looks the agent up again, as the owner.
    for bound in (access, owner_access):
        assert bound._resolver._requesting_user_id == "owner"
        assert bound._resolver._registry is deps.agent_service


def test_api_gateway_deps_report_missing_app_state_binding():
    from api_gateway.dependencies import missing_required_deps

    assert missing_required_deps(None) == ["app.state.api_gateway_deps"]


def test_bind_api_gateway_deps_rejects_incomplete_bindings():
    from api_gateway.dependencies import bind_api_gateway_deps

    app = SimpleNamespace(state=SimpleNamespace())
    deps = _deps(chat_rooms=None)

    with pytest.raises(RuntimeError, match="chat_rooms"):
        bind_api_gateway_deps(app, deps)
    assert not hasattr(app.state, "api_gateway_deps")


def test_bind_api_gateway_deps_stores_deps_on_app_state():
    from api_gateway.dependencies import bind_api_gateway_deps

    app = SimpleNamespace(state=SimpleNamespace())
    deps = _deps()

    bind_api_gateway_deps(app, deps)

    assert app.state.api_gateway_deps is deps


def test_get_api_gateway_deps_reads_request_app_state():
    from api_gateway.dependencies import get_api_gateway_deps

    deps = _deps()
    request = _request_with_state(api_gateway_deps=deps)

    assert get_api_gateway_deps(request) is deps


def test_api_gateway_dependencies_are_app_state_injected_not_route_global():
    from api_gateway.dependencies import bind_api_gateway_deps, get_api_gateway_deps

    app = SimpleNamespace(state=SimpleNamespace())
    deps = _deps()

    bind_api_gateway_deps(app, deps)
    request = _request_with_state(api_gateway_deps=app.state.api_gateway_deps)

    assert get_api_gateway_deps(request) is deps

    source = Path("api_gateway/dependencies.py").read_text()
    assert "app.state.api_gateway_deps = deps" in source
    assert 'getattr(request.app.state, "api_gateway_deps", None)' in source


def test_get_api_gateway_deps_fails_when_startup_did_not_bind():
    from api_gateway.dependencies import get_api_gateway_deps

    request = _request_with_state()

    with pytest.raises(RuntimeError, match="APIGatewayDeps not bound"):
        get_api_gateway_deps(request)


@pytest.mark.parametrize(("provider_name", "field_name"), PROVIDER_FIELD_NAMES)
def test_named_providers_read_expected_fields(provider_name, field_name):
    from api_gateway import dependencies as gateway_deps

    deps = _deps()
    provider = getattr(gateway_deps, provider_name)

    assert provider(deps) is getattr(deps, field_name)


@pytest.mark.parametrize(("provider_name", "_field_name"), PROVIDER_FIELD_NAMES)
def test_named_providers_are_fastapi_dependency_providers(provider_name, _field_name):
    from api_gateway import dependencies as gateway_deps

    provider = getattr(gateway_deps, provider_name)
    parameter = inspect.signature(provider).parameters["deps"]

    assert isinstance(parameter.default, DependsParam)
    assert parameter.default.dependency is gateway_deps.get_api_gateway_deps


def test_get_chat_orchestrator_reads_app_state():
    from api_gateway.dependencies import get_chat_orchestrator

    orchestrator = object()
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(chat_orchestrator=orchestrator))
    )

    assert get_chat_orchestrator(request) is orchestrator


@pytest.mark.parametrize(
    "state", [SimpleNamespace(), SimpleNamespace(chat_orchestrator=None)]
)
def test_get_chat_orchestrator_is_503_before_startup(state):
    from fastapi import HTTPException

    from api_gateway.dependencies import get_chat_orchestrator

    request = SimpleNamespace(app=SimpleNamespace(state=state))

    with pytest.raises(HTTPException) as caught:
        get_chat_orchestrator(request)

    assert caught.value.status_code == 503
    assert caught.value.detail == "Room chat is unavailable"


def test_the_test_apps_fake_chat_orchestrator_is_the_port():
    from chat.protocols import ChatOrchestratorPort
    from tests.conftest import FakeChatOrchestrator

    assert isinstance(FakeChatOrchestrator(), ChatOrchestratorPort)
