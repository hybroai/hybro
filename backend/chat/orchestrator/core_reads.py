"""What the bundled orchestrator reads from the core in process (O2).

Each read is injected by the composition root and typed by a Protocol this
package declares, so nothing here imports a core facade, store or service.
"""

from __future__ import annotations

from typing import Protocol


class ClientRequestIdResolver(Protocol):
    """The ``client_request_id`` of a status, as
    ``execution.events.emit_room_processing_status`` resolves it."""

    async def resolve_client_request_id(
        self,
        message_id: str | None,
        provided_client_request_id: str | None,
    ) -> str | None: ...


__all__ = ["ClientRequestIdResolver"]
