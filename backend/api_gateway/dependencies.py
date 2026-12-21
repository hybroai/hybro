"""Gateway-owned FastAPI dependency context."""

from __future__ import annotations

from dataclasses import dataclass, fields
from typing import Annotated, Any, Literal, Protocol

from fastapi import Depends, HTTPException, Request

from agent.network import AgentNetworkService
from agent.protocols import (
    AgentCapabilityIssueStore,
    AgentCatalog,
    AgentGroupStore,
    AgentInspection,
    AgentNetworkAccess,
    AgentSuggestionService,
)
from api_gateway.client_token import RequestClientDependency, SignedInOwnerDependency
from chat.protocols import ChatOrchestratorPort, ChatRooms
from common.protocols import (
    AgentExclusionReader,
    AgentMatcher,
    AgentRegistry,
    FileStorage,
    RoomOwnershipReader,
    RoomRouteReader,
    SSERouteTransport,
    SSEStateReader,
)
from files.protocols import AnyFileReader
from local_agents.protocols import LocalAgentDiscovery
from session import BoundOwnerSessionAccess, BoundSessionAccess, SessionService
from session.protocols import OwnerSessionAccess, SessionAccess

A2APushOutcome = Literal[
    "accepted", "unauthorized", "invalid", "too_large", "unavailable"
]


@dataclass(frozen=True, slots=True)
class A2APushReceipt:
    """Result of one push notification.

    An unknown, terminal, or token-less call and a wrong token all report
    ``unauthorized``, so the outcome never reveals whether a call exists.
    ``observation_id`` names recorded evidence still to be processed.
    """

    outcome: A2APushOutcome
    observation_id: str | None = None


class A2APushNotificationReceiver(Protocol):
    """The A2A push ingress served by the API Gateway.

    No receiver is bound in this build, so the push route answers 503.
    """

    @property
    def max_body_bytes(self) -> int: ...

    async def authenticate(
        self, call_record_id: str, *, token: str | None
    ) -> A2APushReceipt: ...

    async def receive(
        self, call_record_id: str, *, token: str | None, body: bytes
    ) -> A2APushReceipt: ...

    async def process(self, observation_id: str) -> None: ...


@dataclass(frozen=True, slots=True)
class APIGatewayDeps:
    agent_catalog: AgentCatalog
    agent_service: AgentRegistry
    agent_matcher: AgentMatcher
    capability_issue_service: AgentCapabilityIssueStore
    agent_group_store: AgentGroupStore
    file_storage: FileStorage
    room_ownership_reader: RoomOwnershipReader
    inspection_center: AgentInspection
    chat_rooms: ChatRooms
    room_store: RoomRouteReader
    agent_selection_service: AgentSuggestionService
    sse_store: SSEStateReader
    sse_transport: SSERouteTransport
    agent_exclusion_reader: AgentExclusionReader
    sessions: SessionService
    local_agent_discovery: LocalAgentDiscovery | None = None


def missing_required_deps(deps: APIGatewayDeps | None) -> list[str]:
    if deps is None:
        return ["app.state.api_gateway_deps"]

    optional_fields = {"local_agent_discovery"}

    return [
        field.name
        for field in fields(APIGatewayDeps)
        if getattr(deps, field.name) is None and field.name not in optional_fields
    ]


def bind_api_gateway_deps(app: Any, deps: APIGatewayDeps) -> None:
    missing = missing_required_deps(deps)
    if missing:
        raise RuntimeError("APIGatewayDeps incomplete - missing: " + ", ".join(missing))

    app.state.api_gateway_deps = deps


def get_api_gateway_deps(request: Request) -> APIGatewayDeps:
    deps = getattr(request.app.state, "api_gateway_deps", None)
    if deps is None:
        raise RuntimeError("APIGatewayDeps not bound - startup incomplete")
    return deps


_API_GATEWAY_DEPS_DEPENDENCY = Depends(get_api_gateway_deps)


def is_bound(app: Any) -> bool:
    deps = getattr(app.state, "api_gateway_deps", None)
    return deps is not None and not missing_required_deps(deps)


def get_agent_catalog(
    deps: APIGatewayDeps = _API_GATEWAY_DEPS_DEPENDENCY,
) -> AgentCatalog:
    return deps.agent_catalog


def get_agent_service(
    deps: APIGatewayDeps = _API_GATEWAY_DEPS_DEPENDENCY,
) -> AgentRegistry:
    return deps.agent_service


def get_capability_issue_service(
    deps: APIGatewayDeps = _API_GATEWAY_DEPS_DEPENDENCY,
) -> AgentCapabilityIssueStore:
    return deps.capability_issue_service


def get_agent_group_store(
    deps: APIGatewayDeps = _API_GATEWAY_DEPS_DEPENDENCY,
) -> AgentGroupStore:
    return deps.agent_group_store


def get_local_agent_discovery(
    deps: APIGatewayDeps = _API_GATEWAY_DEPS_DEPENDENCY,
) -> LocalAgentDiscovery | None:
    return deps.local_agent_discovery


def get_file_storage(
    deps: APIGatewayDeps = _API_GATEWAY_DEPS_DEPENDENCY,
) -> FileStorage:
    return deps.file_storage


def get_session_files(request: Request) -> AnyFileReader:
    """The Files of every Session."""
    files = getattr(request.app.state, "session_files", None)
    if files is None:
        raise HTTPException(status_code=503, detail="Session files are unavailable")
    return files


def get_room_ownership_reader(
    deps: APIGatewayDeps = _API_GATEWAY_DEPS_DEPENDENCY,
) -> RoomOwnershipReader:
    return deps.room_ownership_reader


def get_inspection_center(
    deps: APIGatewayDeps = _API_GATEWAY_DEPS_DEPENDENCY,
) -> AgentInspection:
    return deps.inspection_center


def get_chat_rooms(
    deps: APIGatewayDeps = _API_GATEWAY_DEPS_DEPENDENCY,
) -> ChatRooms:
    return deps.chat_rooms


def get_room_store(
    deps: APIGatewayDeps = _API_GATEWAY_DEPS_DEPENDENCY,
) -> RoomRouteReader:
    return deps.room_store


def get_agent_selection_service(
    deps: APIGatewayDeps = _API_GATEWAY_DEPS_DEPENDENCY,
) -> AgentSuggestionService:
    return deps.agent_selection_service


def get_sse_store(
    deps: APIGatewayDeps = _API_GATEWAY_DEPS_DEPENDENCY,
) -> SSEStateReader:
    return deps.sse_store


def get_sse_transport(
    deps: APIGatewayDeps = _API_GATEWAY_DEPS_DEPENDENCY,
) -> SSERouteTransport:
    return deps.sse_transport


def get_a2a_push_receiver(request: Request) -> A2APushNotificationReceiver:
    """The push ingress; none is bound in this build, so this answers 503."""
    receiver = getattr(request.app.state, "a2a_push_receiver", None)
    if receiver is None:
        raise HTTPException(status_code=503, detail="Push ingress is unavailable")
    return receiver


def get_chat_orchestrator(request: Request) -> ChatOrchestratorPort:
    """Room chat's orchestrator, set on ``app.state`` at startup."""
    orchestrator = getattr(request.app.state, "chat_orchestrator", None)
    if orchestrator is None:
        raise HTTPException(status_code=503, detail="Room chat is unavailable")
    return orchestrator


A2APushReceiverDependency = Annotated[
    A2APushNotificationReceiver, Depends(get_a2a_push_receiver)
]


def get_agent_network(
    caller: RequestClientDependency,
    deps: APIGatewayDeps = _API_GATEWAY_DEPS_DEPENDENCY,
) -> AgentNetworkAccess:
    """The owner's agent network, for a Client API request."""
    return _owners_agents(deps, caller.owner.user_id)


AgentNetworkDependency = Annotated[AgentNetworkAccess, Depends(get_agent_network)]


def _owners_agents(deps: APIGatewayDeps, user_id: str) -> AgentNetworkService:
    """The owner's agents, where a Step's agent is looked up."""
    return AgentNetworkService(
        deps.agent_service,
        deps.agent_group_store,
        deps.agent_matcher,
        exclusion_reader=deps.agent_exclusion_reader,
        requesting_user_id=user_id,
    )


def get_session_access(
    caller: RequestClientDependency,
    deps: APIGatewayDeps = _API_GATEWAY_DEPS_DEPENDENCY,
) -> SessionAccess:
    """Bind the Sessions to one client and the owner's agents for one request."""
    return BoundSessionAccess(
        deps.sessions,
        client=caller.client,
        resolver=_owners_agents(deps, caller.owner.user_id),
    )


SessionAccessDependency = Annotated[SessionAccess, Depends(get_session_access)]


def get_owner_session_access(
    owner: SignedInOwnerDependency,
    deps: APIGatewayDeps = _API_GATEWAY_DEPS_DEPENDENCY,
) -> OwnerSessionAccess:
    """The Sessions for the signed-in owner, who sees every client's."""
    return BoundOwnerSessionAccess(
        deps.sessions, resolver=_owners_agents(deps, owner.user_id)
    )


OwnerSessionAccessDependency = Annotated[
    OwnerSessionAccess, Depends(get_owner_session_access)
]
