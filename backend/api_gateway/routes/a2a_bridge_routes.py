"""Loopback-only A2A bridge ingress for HarnessRouter kimi harnesses.

Hybro fetches the bridged agent card and posts JSON-RPC requests here; the
bridge service owns task admission and loopback enforcement.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from a2a_bridge.protocols import A2ABridgeForbiddenError
from api_gateway.dependencies import A2ABridgeDependency
from api_gateway.registry import mark_declared_owner

MAX_BODY_BYTES = 1024 * 1024

router = APIRouter(
    prefix="/a2a/bridge",
    responses={
        "default": {
            "description": (
                "A2A bridge rejection (403 non-loopback, 404 unknown agent, "
                "413 too large, 503 unavailable)."
            )
        }
    },
)


def _declared_length_rejection(request: Request) -> JSONResponse | None:
    declared = request.headers.get("content-length")
    if declared is None:
        return None
    if not declared.isdigit():
        return JSONResponse({"detail": "Invalid Content-Length"}, status_code=400)
    if int(declared) > MAX_BODY_BYTES:
        return JSONResponse({"detail": "Payload too large"}, status_code=413)
    return None


async def _bounded_body(request: Request) -> bytes | JSONResponse:
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_BODY_BYTES:
            return JSONResponse({"detail": "Payload too large"}, status_code=413)
    return bytes(body)


@router.get(
    "/{agent_id}/.well-known/agent-card.json",
    response_class=JSONResponse,
)
async def get_a2a_bridge_card(
    agent_id: str,
    request: Request,
    bridge: A2ABridgeDependency,
) -> JSONResponse:
    return await _card_response(agent_id, request, bridge)


@router.get(
    "/{agent_id}/.well-known/agent.json",
    response_class=JSONResponse,
)
async def get_a2a_bridge_card_alias(
    agent_id: str,
    request: Request,
    bridge: A2ABridgeDependency,
) -> JSONResponse:
    return await _card_response(agent_id, request, bridge)


async def _card_response(
    agent_id: str, request: Request, bridge: A2ABridgeDependency
) -> JSONResponse:
    """Serve one bridged Agent Card under the same loopback rule as JSON-RPC.

    The card routes share the bridge's ``require_loopback`` setting, so a
    non-loopback caller gets 403 here just as it does on the POST route.
    """
    client_host = request.client.host if request.client else None
    try:
        card = await bridge.get_card(agent_id, client_host=client_host)
    except A2ABridgeForbiddenError:
        raise HTTPException(
            status_code=403, detail="A2A bridge is only reachable from loopback"
        ) from None
    if card is None:
        raise HTTPException(status_code=404, detail="Agent card not found")
    return JSONResponse(card)


@router.post("/{agent_id}", response_class=JSONResponse)
async def receive_a2a_bridge_jsonrpc(
    agent_id: str,
    request: Request,
    bridge: A2ABridgeDependency,
) -> JSONResponse:
    rejection = _declared_length_rejection(request)
    if rejection is not None:
        return rejection
    raw = await _bounded_body(request)
    if isinstance(raw, JSONResponse):
        return raw
    try:
        body: Any = json.loads(raw)
    except ValueError:
        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "Parse error"},
            }
        )
    if not isinstance(body, dict):
        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request"},
            }
        )
    client_host = request.client.host if request.client else None
    try:
        result = await bridge.handle_jsonrpc(agent_id, body, client_host=client_host)
    except A2ABridgeForbiddenError:
        return JSONResponse(
            {"detail": "A2A bridge is only reachable from loopback"},
            status_code=403,
        )
    return JSONResponse(result)


mark_declared_owner(router, __name__)
