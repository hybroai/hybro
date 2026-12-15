"""What the bundled orchestrator reads from the core in process (O2).

Each read is injected by the composition root and typed by a Protocol this
package declares, so nothing here imports a core facade, store or service.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, Protocol


class PendingQuestionReader(Protocol):
    """The room's pending questions, as ``execution``'s HITL manager reads them."""

    async def get_pending_requests(self, conversation_id: str) -> list[Any]: ...


class ActiveRunReader(Protocol):
    """The room's Runs that have not ended, as the canonical reader lists them."""

    async def get_runs_for_room(self, conversation_id: str) -> list[Any]: ...


class RoomEpochReader(Protocol):
    """The room's active epoch record, whose ``epoch`` is an ``int`` of at
    least 1; ``None`` for a room being deleted or one older than epochs.

    Typed ``Any``: the package may not import the record's class.
    """

    async def read_active(self, conversation_id: str) -> Any: ...


class ClientRequestIdResolver(Protocol):
    """The ``client_request_id`` of a status, as
    ``contracts.status_events.emit_room_processing_status`` resolves it."""

    async def resolve_client_request_id(
        self,
        message_id: str | None,
        provided_client_request_id: str | None,
    ) -> str | None: ...


class MessageStatusReader(Protocol):
    """Whether the room log holds one of ``statuses`` as a processing
    status of ``message_id``, as ``RoomEventStore.has_status`` answers."""

    async def has_status(
        self, conversation_id: str, message_id: str, statuses: Iterable[str]
    ) -> bool: ...


__all__ = [
    "ActiveRunReader",
    "ClientRequestIdResolver",
    "MessageStatusReader",
    "PendingQuestionReader",
    "RoomEpochReader",
]
