"""A read-only view of stored HITL requests, for the room timeline.

Room messages from 0.4.x name a stored HITL request in their task metadata;
the timeline reads it back so the message keeps its card. Nothing in this
build writes ``hitl_requests``.
"""

from __future__ import annotations

from typing import Any

from common.protocols import MongoCollection

HITL_REQUESTS_COLLECTION = "hitl_requests"


class StoredHITLRequestReader:
    """``HITLProjectionReader`` over the ``hitl_requests`` collection."""

    def __init__(self, hitl_requests: MongoCollection) -> None:
        self._hitl_requests = hitl_requests

    async def get_hitl_request(self, request_id: str) -> dict[str, Any] | None:
        return await self._hitl_requests.find_one({"request_id": request_id})
