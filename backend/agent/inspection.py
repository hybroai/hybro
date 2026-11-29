from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from a2a_adapter import inspection as a2a_inspection
from agent.card_validation import validate_agent_card_data
from common.observability import events as E
from common.observability import get_logger
from models.error import AgentNotFoundError
from models.request import InspectionCenterRequest
from models.response import InspectionCenterResponse

logger = get_logger(__name__)


AgentCardValidator = Callable[[dict[str, Any]], Awaitable[list[str]]]


class AgentInspectionService:
    def __init__(self, validator: AgentCardValidator | None = None) -> None:
        self._validate_agent_card = validator or validate_agent_card_data

    async def inspect_agent_card(
        self, request: InspectionCenterRequest
    ) -> InspectionCenterResponse:
        try:
            agent_url = request.agent_url
            if not agent_url:
                raise AgentNotFoundError(
                    status_code=400,
                    error_code="Agent Fetch Error",
                    error_message="Agent URL is required.",
                )
        except Exception:
            logger.emit(E.AGENT_INSPECTION_REQUEST_REJECTED, inspection="agent_card")
            raise AgentNotFoundError(
                status_code=400,
                error_code="Agent Fetch Error",
                error_message="Agent URL is invalid.",
            ) from None

        try:
            card = await a2a_inspection.fetch_agent_card_for_inspection(agent_url)
        except Exception as e:
            logger.emit(E.AGENT_INSPECTION_FAILED, exc=e, inspection="agent_card")
            status_code, message = a2a_inspection.card_fetch_failure(e)
            return InspectionCenterResponse(
                agent_url=agent_url, result=[message], status_code=status_code
            )
        try:
            validation_errors = await self._validate_agent_card(
                card.model_dump(exclude_none=False)
            )
        except Exception as e:
            logger.emit(E.AGENT_INSPECTION_FAILED, exc=e, inspection="agent_card")
            return InspectionCenterResponse(
                agent_url=agent_url,
                result=["The agent card could not be validated."],
                status_code=500,
            )
        return InspectionCenterResponse(
            agent_url=agent_url,
            agent_card=card,
            result=validation_errors,
            status_code=422 if validation_errors else 200,
        )

    async def inspect_a2a_connection(
        self, request: InspectionCenterRequest
    ) -> InspectionCenterResponse:
        try:
            agent_url = request.agent_url
            if not agent_url:
                raise AgentNotFoundError(
                    status_code=400,
                    error_code="Agent Fetch Error",
                    error_message="Agent URL is required.",
                )
        except Exception:
            logger.emit(
                E.AGENT_INSPECTION_REQUEST_REJECTED, inspection="a2a_connection"
            )
            raise AgentNotFoundError(
                status_code=400,
                error_code="Agent Fetch Error",
                error_message="Agent URL is invalid.",
            ) from None

        try:
            probe_text = getattr(request, "probe_text", None)
            response = (
                await a2a_inspection.inspect_a2a_connection(
                    str(agent_url), probe_text=probe_text
                )
                if probe_text is not None
                else await a2a_inspection.inspect_a2a_connection(str(agent_url))
            )
            return InspectionCenterResponse(
                agent_url=agent_url,
                agent_card=response.get("agent_card"),
                result=response.get("result") or [],
                status_code=response.get("status_code", 500),
            )
        except Exception as e:
            logger.emit(E.AGENT_INSPECTION_FAILED, exc=e, inspection="a2a_connection")
            # The probe itself reports send failures; an exception here comes
            # from fetching the card first.
            status_code, message = a2a_inspection.card_fetch_failure(e)
            return InspectionCenterResponse(
                agent_url=agent_url,
                agent_card=None,
                result=[message],
                status_code=status_code,
            )


__all__ = ["AgentInspectionService"]
