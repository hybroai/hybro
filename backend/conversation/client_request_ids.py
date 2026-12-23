"""The ``client_request_id`` of a processing status.

Moved from ``execution/client_request_id.py``.
"""

from __future__ import annotations

from conversation.protocols import ClientRequestIdResolver


class SSEClientRequestIdResolver:
    """The given ``client_request_id``, else the one of the status's message."""

    def __init__(self, resolver: ClientRequestIdResolver) -> None:
        self._resolver = resolver

    async def resolve_client_request_id(
        self,
        message_id: str | None,
        provided_client_request_id: str | None,
    ) -> str | None:
        if provided_client_request_id:
            return provided_client_request_id
        if not message_id:
            return None
        return await self._resolver.resolve_client_request_id_for_message_id(message_id)
