"""The deprecated A2A push route, which goes in the release after this one.

Hybro reads an agent's task to its end and gives no agent this address, so a
notification belongs to no call: every one gets the answer that a released Hybro
gives for an unknown or ended call. This route reads and logs nothing of the request.
"""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from api_gateway.registry import mark_declared_owner

router = APIRouter(prefix="/a2a/push")


@router.post(
    "/{call_record_id}",
    status_code=401,
    response_class=JSONResponse,
    response_description="Every push notification is rejected.",
    deprecated=True,
)
async def receive_a2a_push(call_record_id: str) -> JSONResponse:
    """Reject every push notification: Hybro reads tasks instead."""
    return JSONResponse({"detail": "Push notification rejected"}, status_code=401)


mark_declared_owner(router, __name__)
