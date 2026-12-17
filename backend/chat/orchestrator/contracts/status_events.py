"""A send's acknowledgement and its processing status.

Copied from ``execution/events.py`` and
``execution/translators.py``;
the package may not import them.
"""

from __future__ import annotations

from enum import Enum
from typing import Any

from chat.orchestrator.core_reads import ClientRequestIdResolver
from common.dto import ExecutionAck, ProcessingStatusEvent
from common.observability import events as E
from common.observability import get_logger
from common.protocols import EventPublisher
from models.response import RoomCenterUserMessageResponse

ProcessingStatusLike = str | Enum
logger = get_logger(__name__)

# Details of the FAILED status for a send whose Run could not start.
START_FAILED_DETAILS = "Message processing could not start."

SUPPORTED_TYPED_PROCESSING_STATUSES = {
    "queued",
    "processing",
    "awaiting_input",
    "completed",
    "failed",
    "canceled",
    "rejected",
    "rate_limited",
    "error",
}


def _processing_status_value(status: ProcessingStatusLike) -> str:
    return str(getattr(status, "value", status))


def _normalize_processing_status(status: ProcessingStatusLike) -> str:
    value = _processing_status_value(status)
    if value not in SUPPORTED_TYPED_PROCESSING_STATUSES:
        raise ValueError(f"Unsupported ProcessingStatusEvent status: {value}")
    return value


def _typed_processing_status_details(
    details: dict[str, Any] | None,
    error_message: str | None,
) -> dict[str, Any] | None:
    if details is not None:
        return details
    if error_message:
        return {"message": error_message}
    return None


def _require_frontend_message_id(message_id: str | None) -> str:
    if not message_id:
        raise ValueError("ProcessingStatusEvent requires frontend message_id")
    return message_id


async def _resolve_processing_status_client_request_id(
    resolver: ClientRequestIdResolver,
    message_id: str | None,
    client_request_id: str | None,
) -> str | None:
    try:
        return await resolver.resolve_client_request_id(message_id, client_request_id)
    except Exception as exc:
        logger.emit(
            E.CLIENT_REQUEST_ID_RESOLUTION_FAILED,
            exc=exc,
            message_id=message_id,
            client_request_id=client_request_id,
        )
        return client_request_id


async def emit_processing_status(
    *,
    conversation_id: str,
    status: ProcessingStatusLike,
    message_id: str | None,
    event_publisher: EventPublisher,
    client_request_id_resolver: ClientRequestIdResolver,
    lifecycle_message_id: str | None = None,
    client_request_id: str | None = None,
    details: dict[str, Any] | None = None,
    error_message: str | None = None,
    agents: list[dict] | None = None,
) -> None:
    status_value = _normalize_processing_status(status)
    frontend_message_id = _require_frontend_message_id(message_id)
    await event_publisher.emit(
        ProcessingStatusEvent(
            conversation_id=conversation_id,
            message_id=frontend_message_id,
            status=status_value,
            related_message_id=lifecycle_message_id,
            details=_typed_processing_status_details(details, error_message),
            client_request_id=await _resolve_processing_status_client_request_id(
                client_request_id_resolver, message_id, client_request_id
            ),
            agents=agents,
        )
    )


def _room_processing_status_details(
    details: dict[str, Any] | str | None,
    error_message: str | None,
) -> dict[str, Any] | None:
    if isinstance(details, dict):
        return details
    if isinstance(details, str):
        return {"message": details}
    if error_message:
        return {"message": error_message}
    return None


def _room_processing_status_error_message(
    status: ProcessingStatusLike,
    details: dict[str, Any] | str | None,
    error_message: str | None,
) -> str | None:
    if error_message:
        return error_message
    status_value = _processing_status_value(status)
    if isinstance(details, str) and status_value in {"failed", "canceled"}:
        return details
    return None


async def emit_room_processing_status(
    *,
    conversation_id: str,
    status: ProcessingStatusLike,
    message_id: str | None,
    event_publisher: EventPublisher,
    client_request_id_resolver: ClientRequestIdResolver,
    lifecycle_message_id: str | None = None,
    client_request_id: str | None = None,
    details: dict[str, Any] | str | None = None,
    error_message: str | None = None,
    agents: list[dict] | None = None,
) -> None:
    normalized_error = _room_processing_status_error_message(
        status, details, error_message
    )
    await emit_processing_status(
        conversation_id=conversation_id,
        status=status,
        message_id=message_id,
        event_publisher=event_publisher,
        client_request_id_resolver=client_request_id_resolver,
        lifecycle_message_id=lifecycle_message_id,
        client_request_id=client_request_id,
        details=_room_processing_status_details(details, normalized_error),
        error_message=normalized_error,
        agents=agents,
    )


def room_response_to_execution_ack(
    response: RoomCenterUserMessageResponse,
) -> ExecutionAck:
    return ExecutionAck(
        conversation_id=response.conversation_id,
        message_id=response.message_id,
        dispatch_root_message_id=response.dispatch_root_message_id,
        user_id=response.user_id,
        user_name=response.user_name,
        message=response.message.model_dump(mode="json") if response.message else None,
        message_list=(
            [message.model_dump(mode="json") for message in response.message_list]
            if response.message_list is not None
            else None
        ),
        scope_resolution_error=(
            response.scope_resolution_error.model_dump(mode="json")
            if response.scope_resolution_error
            else None
        ),
        preflight_outcome=response.preflight_outcome,
        preflight_details=response.preflight_details,
        success=response.success,
        error=response.error,
        status_code=response.status_code,
        should_start_orchestration=bool(response.dispatch_root_message_id),
    )
