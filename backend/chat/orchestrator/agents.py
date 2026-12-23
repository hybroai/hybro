"""The one agent lookup of a chat send and of a new room.

Room chat asks the Client API's discovery, once per send, before anything is
stored. A lookup only reads, so it is cut after ``LOOKUP_SECONDS``.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass

from chat.orchestrator.client import (
    ClientApi,
    ClientApiError,
    DirectWaits,
    InvalidRequest,
)
from common.dto import MembershipSeed, RoomInfo, RoomMembers
from common.dto.execution import AgentScopeInput
from common.errors import ExternalServiceError
from common.observability import events as E
from common.observability import log_id
from common.utils.logger import get_logger
from models.agent_network import AgentDiscoveryResponse

logger = get_logger(__name__)

LOOKUP_SECONDS = 5.0

LOOKUP_FAILED = "Agent selection failed. Please try again."
_FOREIGN_GROUP = "You do not have permission to use this saved group"


@dataclass(frozen=True, slots=True)
class ScopeRefusal:
    """A send whose scope names agents it cannot use."""

    status_code: int
    error: str
    code: str | None = None


class AgentLookup:
    def __init__(
        self, client: ClientApi, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._client = client
        self._clock = clock

    async def for_send(
        self, scope: AgentScopeInput, room: RoomInfo, *, client_request_id: str
    ) -> AgentDiscoveryResponse | ScopeRefusal:
        """The agents the turn may offer, or why the scope is refused."""

        if scope.source == "room_default" and not room.agent_ids:
            return ScopeRefusal(
                400,
                "This room has no agents. Add agents before sending a message.",
                "empty_scope",
            )
        group_id = scope.group_id if scope.source == "saved_group" else None
        async with self._limit(
            room_id=log_id(room.conversation_id),
            client_request_id=log_id(client_request_id),
        ) as deadline:
            try:
                listing = await self._discover(group_id, deadline)
            except ClientApiError as exc:
                if _unknown_group(group_id, exc):
                    return ScopeRefusal(
                        404,
                        "The selected agent group no longer exists. "
                        "Please choose a different group.",
                        "group_not_usable",
                    )
                if _foreign_group(group_id, exc):
                    return ScopeRefusal(403, _FOREIGN_GROUP)
                raise
        if group_id is not None and not listing.agents:
            return ScopeRefusal(
                400, "The selected agent group has no available agents.", "empty_scope"
            )
        if scope.source == "mention":
            unlisted = _unlisted(scope.agent_ids, listing)
            if unlisted:
                return ScopeRefusal(
                    400,
                    "Invalid or unauthorized selected candidate targets: "
                    + ", ".join(unlisted),
                    "unauthorized_candidate_scope",
                )
        return listing

    async def resolve_members(self, seed: MembershipSeed) -> RoomMembers:
        """The members of a new room; ``ValueError`` when they are refused."""

        if seed.mode == "saved_group":
            return await self._group_members(seed.group_id)
        if seed.mode == "all_current_agents":
            async with self._limit() as deadline:
                listing = await self._discover(None, deadline)
            return RoomMembers(
                agent_set=_names(listing),
                membership_origin="all_current_agents",
                membership_origin_status="seeded_never_edited",
            )
        names: dict[str, str] = {}
        if seed.agent_ids:
            async with self._limit() as deadline:
                listing = await self._discover(None, deadline)
            unlisted = _unlisted(seed.agent_ids, listing)
            if unlisted:
                raise ValueError(
                    f"These agents are not available: {', '.join(unlisted)}"
                )
            names = _names(listing)
        return RoomMembers(
            agent_set={agent_id: names[agent_id] for agent_id in seed.agent_ids or []},
            membership_origin="manual",
            membership_origin_status="manual",
        )

    async def _group_members(self, group_id: str | None) -> RoomMembers:
        if not group_id:
            raise ValueError("group_id is required for saved_group seed input")
        async with self._limit() as deadline:
            try:
                listing = await self._discover(group_id, deadline)
            except ClientApiError as exc:
                if _unknown_group(group_id, exc):
                    raise ValueError(f"Saved group {group_id} not found") from None
                if _foreign_group(group_id, exc):
                    raise ValueError(_FOREIGN_GROUP) from None
                raise
            saved = await self._client.groups(waits=DirectWaits(), deadline=deadline)
        for group in saved.groups:
            if group.group_id == group_id:
                return RoomMembers(
                    agent_set=_names(listing),
                    membership_origin="saved_group",
                    membership_origin_status="seeded_never_edited",
                    source_group_id=group_id,
                    source_group_name=group.name,
                )
        raise ValueError(f"Saved group {group_id} not found")

    async def _discover(
        self, group_id: str | None, deadline: float
    ) -> AgentDiscoveryResponse:
        return await self._client.discover(
            group_id, waits=DirectWaits(), deadline=deadline
        )

    @asynccontextmanager
    async def _limit(self, **ids: str) -> AsyncIterator[float]:
        """One lookup's time limit, and what its failure becomes."""

        try:
            async with asyncio.timeout(LOOKUP_SECONDS):
                yield self._clock() + LOOKUP_SECONDS
        except (TimeoutError, ClientApiError) as exc:
            logger.emit(
                E.CHAT_AGENT_LOOKUP_FAILED,
                error_class=type(exc).__name__,
                status=getattr(exc, "status", None),
                **ids,
            )
            raise ExternalServiceError(LOOKUP_FAILED) from None


def _unknown_group(group_id: str | None, exc: ClientApiError) -> bool:
    return group_id is not None and (
        isinstance(exc, InvalidRequest) or (exc.status, exc.code) == (404, "NOT_FOUND")
    )


def _foreign_group(group_id: str | None, exc: ClientApiError) -> bool:
    return group_id is not None and (exc.status, exc.code) == (403, "FORBIDDEN")


def _names(listing: AgentDiscoveryResponse) -> dict[str, str]:
    return {agent.agent_id: agent.name for agent in listing.agents}


def _unlisted(agent_ids: list[str], listing: AgentDiscoveryResponse) -> list[str]:
    listed = {agent.agent_id for agent in listing.agents}
    return [item for item in dict.fromkeys(agent_ids) if item not in listed]


__all__ = ["AgentLookup", "ScopeRefusal"]
