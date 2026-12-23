"""Conversation ports.

``ConversationMessageWriter`` is the write surface other modules use to write
agent-message documents in ``room_agent_messages``; Conversation owns the
collection, the timeline normalization, and the projection guards. It writes;
callers keep their own finalization decisions. ``ClientRequestIdResolver``
resolves the ``client_request_id`` that correlates a message with its
originating request.
"""

from __future__ import annotations

from typing import Any, Literal, Protocol, runtime_checkable

from models.room import RoomAgentMessage

FinalMessageWriteOutcome = Literal["accepted", "replayed", "conflict"]


@runtime_checkable
class ConversationMessageWriter(Protocol):
    async def persist_final_agent_message(
        self, document: dict[str, Any]
    ) -> FinalMessageWriteOutcome: ...


@runtime_checkable
class ClientRequestIdResolver(Protocol):
    async def resolve_client_request_id_for_agent_message(
        self, room_agent_message: RoomAgentMessage
    ) -> str | None: ...

    async def resolve_client_request_id_for_message_id(
        self, message_id: str
    ) -> str | None: ...


__all__ = [
    "ClientRequestIdResolver",
    "ConversationMessageWriter",
    "FinalMessageWriteOutcome",
]
