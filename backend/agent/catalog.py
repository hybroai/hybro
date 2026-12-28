"""Serve the ``/agent/*`` routes over the agent facade with public views."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass

from agent.facade import AgentFacade, AgentRegistrationConflict
from agent.views import agent_card_view, agent_view
from common.dto import AgentAddress, AgentInfo, AgentRouteResponse, AgentView
from common.observability import events as E
from common.observability import get_logger

logger = get_logger(__name__)

# Clients get these texts, never an exception's: it can hold an address.
_NOT_FOUND = "Agent not found"
_CARD_UNREADABLE = (
    "Hybro couldn't read an Agent Card at this address. Check the address and "
    "that the agent is running, then try again."
)
_NOT_ADDED = "The agent couldn't be added. Try again."
_LIST_FAILED = "The agents couldn't load. Try again."
_CONFLICTS = {
    "already_registered": (
        "You already added an agent at this address. Look for it in Agents."
    ),
    "owned_by_another_provider": "Hybro already has an agent at this address.",
    "active_local_discovery": (
        "Hybro already found an agent at this address. Look for it in Agents. "
        "If it isn't there, try again."
    ),
}


@dataclass(frozen=True, slots=True)
class OwnerName:
    """The owner record's identity and name, for an agent's provider name."""

    user_id: str
    name: str


OwnerLookup = Callable[[], Awaitable[OwnerName | None]]


async def _no_owner() -> OwnerName | None:
    return None


class AgentCatalogService:
    def __init__(
        self,
        facade: AgentFacade,
        *,
        liveness_checker: Callable[[AgentInfo], Awaitable[AgentInfo]],
        owner: OwnerLookup = _no_owner,
    ) -> None:
        self._facade = facade
        self._liveness_checker = liveness_checker
        self._owner = owner

    async def _views(self, infos: Iterable[AgentInfo]) -> list[AgentView]:
        owner = await self._owner()
        return [_view(info, owner) for info in infos]

    async def register(self, *, agent_url: str, provider_id: str) -> AgentRouteResponse:
        try:
            info = await self._facade.register_agent(agent_url, provider_id)
        except AgentRegistrationConflict as exc:
            logger.emit(
                E.AGENT_REGISTRATION_FAILED,
                level=logging.WARNING,
                exc=exc,
                provider_id=provider_id,
                error_code=exc.code,
            )
            return AgentRouteResponse(
                success=False,
                error=_CONFLICTS[exc.code],
                error_code=exc.code,
                status_code=409,
            )
        except ValueError as exc:
            # The address is not valid, or no usable card is there.
            logger.emit(
                E.AGENT_REGISTRATION_FAILED,
                level=logging.WARNING,
                exc=exc,
                provider_id=provider_id,
            )
            return AgentRouteResponse(
                success=False, error=_CARD_UNREADABLE, status_code=500
            )
        except Exception as exc:
            logger.emit(E.AGENT_REGISTRATION_FAILED, exc=exc, provider_id=provider_id)
            return AgentRouteResponse(success=False, error=_NOT_ADDED, status_code=500)
        return AgentRouteResponse(success=True, agent=(await self._views([info]))[0])

    async def list_for_provider(self, *, provider_id: str) -> AgentRouteResponse:
        infos = await self._facade.list_agents(provider_id)
        return AgentRouteResponse(success=True, agents=await self._views(infos))

    async def delete(self, *, agent_id: str, provider_id: str) -> AgentRouteResponse:
        existing = await self._facade.get_agent(agent_id)
        if existing is None:
            return AgentRouteResponse(success=False, error=_NOT_FOUND, status_code=404)
        if existing.provider_id != provider_id:
            return AgentRouteResponse(
                success=False,
                error="You do not have permission to delete this agent",
                status_code=403,
            )
        if not await self._facade.delete_agent(agent_id, provider_id):
            return AgentRouteResponse(success=False, error=_NOT_FOUND, status_code=404)
        return AgentRouteResponse(success=True)

    async def resolve_card(self, *, agent_url: str) -> AgentRouteResponse:
        card = await self._facade.resolve_agent_card_from_url(agent_url)
        if card is None:
            return AgentRouteResponse(
                success=False,
                error=_CARD_UNREADABLE,
                status_code=404,
            )
        return AgentRouteResponse(
            success=True,
            card=agent_card_view(
                card.raw_card, name=card.name, description=card.description
            ),
        )

    async def get_visible(
        self, *, agent_id: str, user_id: str | None
    ) -> AgentRouteResponse:
        info = await self._visible(agent_id, user_id)
        if info is None:
            return AgentRouteResponse(success=False, error=_NOT_FOUND, status_code=404)
        info = await self._liveness_checker(info)
        return AgentRouteResponse(success=True, agent=(await self._views([info]))[0])

    async def _visible(self, agent_id: str, user_id: str | None) -> AgentInfo | None:
        info = await self._facade.get_agent(agent_id)
        if info is None or (
            not info.is_public and (user_id is None or info.provider_id != user_id)
        ):
            return None
        return info

    async def address(
        self, *, agent_id: str, user_id: str | None
    ) -> AgentAddress | None:
        """The address an agent this user sees is registered under; None without one."""
        info = await self._visible(agent_id, user_id)
        return AgentAddress(address=info.url) if info and info.url else None

    async def list_visible(
        self, *, user_id: str | None, active_only: bool = False
    ) -> AgentRouteResponse:
        try:
            infos = await self._facade.list_visible_agents(
                user_id=user_id,
                active_only=active_only,
            )
        except Exception as exc:
            logger.emit(
                E.VISIBLE_AGENTS_LIST_FAILED,
                exc=exc,
                user_id=user_id,
                active_only=active_only,
            )
            return AgentRouteResponse(
                success=False, error=_LIST_FAILED, status_code=500
            )
        return AgentRouteResponse(success=True, agents=await self._views(infos))


def _view(info: AgentInfo, owner: OwnerName | None) -> AgentView:
    """The public view; an agent the owner registered names the owner."""
    view = agent_view(info)
    if view.provider_organization:
        return view
    name = owner.name if owner and info.provider_id == owner.user_id else None
    return view.model_copy(update={"provider_name": name})


__all__ = ["AgentCatalogService", "OwnerLookup", "OwnerName"]
