"""SDK request construction.

Every outbound A2A request object is built here, so no other module has to know
the SDK's request shapes. A2A 1.0 renamed the JSON-RPC operations, but callers
keep expressing intent (send / get / cancel) and the SDK transport maps it to
the wire method for the interface's protocol version.
"""

from __future__ import annotations

from a2a.types import (
    CancelTaskRequest,
    GetTaskRequest,
    SendMessageRequest,
)


def build_send_message_request(
    message: object,
    *,
    accepted_output_modes: list[str] | None = None,
    blocking: bool = True,
) -> SendMessageRequest:
    from a2a.types import Message

    if not isinstance(message, Message):
        raise TypeError("build_send_message_request requires an SDK Message")
    request = SendMessageRequest(message=message)
    if accepted_output_modes:
        request.configuration.accepted_output_modes.extend(accepted_output_modes)
    if not blocking:
        request.configuration.return_immediately = True
    return request


def build_get_task_request(
    task_id: str, *, history_length: int | None = None
) -> GetTaskRequest:
    return GetTaskRequest(id=task_id, history_length=history_length)


def build_cancel_task_request(task_id: str) -> CancelTaskRequest:
    return CancelTaskRequest(id=task_id)


__all__ = [
    "build_cancel_task_request",
    "build_get_task_request",
    "build_send_message_request",
]
