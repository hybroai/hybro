from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from agent.protocols import AgentCatalog
from api_gateway.dependencies import (
    get_agent_catalog,
    get_local_agent_discovery,
)
from api_gateway.owner_session import get_current_user
from common.auth import ClerkUser
from common.dto import AgentAddress, AgentRouteResponse
from common.observability import events as E
from common.observability import get_logger
from local_agents.models import DiscoveryTrigger, LocalAgentDiscoveryResult
from local_agents.protocols import LocalAgentDiscovery
from models.request import InspectionCenterRequest

router = APIRouter()
logger = get_logger(__name__)

_DISCOVERY_OFF = (
    "Finding local agents is switched off. Turn it on in Settings, Local agents, "
    "then restart Hybro."
)
_DISCOVERY_FAILED = "Hybro couldn't look for local agents. Try again."


# ============= PROTECTED ENDPOINTS (Auth Required) =============


@router.post("/local-agents/discovery")
async def discover_local_agents(
    user: ClerkUser = Depends(get_current_user),
    discovery: LocalAgentDiscovery | None = Depends(get_local_agent_discovery),
) -> LocalAgentDiscoveryResult:
    """Discover A2A agents running on the Docker host."""
    del user
    if discovery is None:
        logger.emit(E.LOCAL_AGENT_DISCOVERY_REFUSED)
        raise HTTPException(status_code=503, detail=_DISCOVERY_OFF)
    try:
        return await discovery.request_discovery(DiscoveryTrigger.MANUAL)
    except (OSError, RuntimeError) as exc:
        logger.emit(
            E.LOCAL_AGENT_DISCOVERY_CYCLE_FAILED,
            exc=exc,
            trigger=DiscoveryTrigger.MANUAL,
        )
        raise HTTPException(status_code=503, detail=_DISCOVERY_FAILED) from exc


@router.post("/agent/registerAgent")
async def register_agent(
    request: Request,
    user: ClerkUser = Depends(get_current_user),
    catalog: AgentCatalog = Depends(get_agent_catalog),
) -> AgentRouteResponse:
    """Register a new agent - PROTECTED"""
    request_data = await request.json()
    agent_url = request_data.get("agent_url")
    # we should use current user's clerk id as provider_id
    provider_id = user.user_id

    if not agent_url:
        raise HTTPException(status_code=400, detail="agent_url is required")
    response = await catalog.register(
        agent_url=agent_url,
        provider_id=provider_id,
    )

    if not response.success and response.status_code == 409:
        raise HTTPException(
            status_code=409,
            detail={"code": response.error_code, "message": response.error},
        )

    return response


@router.get("/agent/getAgent/me")
async def get_agent_by_provider(
    user: ClerkUser = Depends(get_current_user),
    catalog: AgentCatalog = Depends(get_agent_catalog),
) -> AgentRouteResponse:
    """Get agents by provider id - PROTECTED (requires authentication)"""
    provider_id = user.user_id
    if not provider_id:
        raise HTTPException(status_code=400, detail="provider_id is required")

    return await catalog.list_for_provider(provider_id=provider_id)


@router.post("/agent/deleteAgent")
async def delete_agent(
    request: Request,
    user: ClerkUser = Depends(get_current_user),
    catalog: AgentCatalog = Depends(get_agent_catalog),
) -> AgentRouteResponse:
    """Delete an agent - PROTECTED (requires authentication and ownership)"""
    request_data = await request.json()
    agent_id = request_data.get("agent_id")

    if not agent_id or not agent_id.strip():
        raise HTTPException(status_code=400, detail="agent_id is required")
    response = await catalog.delete(
        agent_id=agent_id,
        provider_id=user.user_id,
    )
    if not response.success and response.status_code in {
        403,
        404,
    }:
        raise HTTPException(
            status_code=response.status_code,
            detail=response.error,
        )

    return response


@router.post("/agent/getAgentCardFromUrl")
async def get_agent_card_from_url(
    body: InspectionCenterRequest,
    user: ClerkUser = Depends(get_current_user),
    catalog: AgentCatalog = Depends(get_agent_catalog),
) -> AgentRouteResponse:
    """Get the agent card at an owner-supplied URL - PROTECTED.

    The backend fetches the URL, so only a signed-in owner may ask for it.
    """
    del user
    return await catalog.resolve_card(agent_url=body.agent_url)


@router.get("/agent/getAgent/{agent_id}")
async def get_agent(
    agent_id: str,
    user: ClerkUser = Depends(get_current_user),
    catalog: AgentCatalog = Depends(get_agent_catalog),
) -> AgentRouteResponse:
    """Get an agent the signed-in owner can see, by id."""
    if not agent_id:
        raise HTTPException(status_code=400, detail="agent_id is required")
    if not agent_id.strip():
        return AgentRouteResponse(
            success=False,
            error="agent_id is required",
            status_code=400,
        )

    return await catalog.get_visible(
        agent_id=agent_id,
        user_id=user.user_id,
    )


@router.get(
    "/agent/{agent_id}/address", responses={404: {"description": "Agent not found"}}
)
async def get_agent_address(
    agent_id: str,
    response: Response,
    user: ClerkUser = Depends(get_current_user),
    catalog: AgentCatalog = Depends(get_agent_catalog),
) -> AgentAddress:
    """Get the address the agent is registered under.

    No other read of the agent has it, and no client can read it.
    """
    address = await catalog.address(agent_id=agent_id, user_id=user.user_id)
    if address is None:
        raise HTTPException(status_code=404, detail="Agent not found")
    response.headers["Cache-Control"] = "no-store"
    return address


@router.get("/agent/getAllAgents")
async def get_agent_list(
    active_only: bool = Query(
        False,
        description="Return only active agents when true",
    ),
    user: ClerkUser = Depends(get_current_user),
    catalog: AgentCatalog = Depends(get_agent_catalog),
) -> AgentRouteResponse:
    """Get visible agents, optionally filtering to active agents."""
    return await catalog.list_visible(
        user_id=user.user_id,
        active_only=active_only,
    )
