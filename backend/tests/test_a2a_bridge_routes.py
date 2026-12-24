from __future__ import annotations

from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from a2a_bridge.protocols import A2ABridgeForbiddenError
from api_gateway.routes.a2a_bridge_routes import MAX_BODY_BYTES, router


class FakeBridgeService:
    def __init__(self) -> None:
        self.card: dict[str, Any] | None = {"name": "Kimi — Dev"}
        self.calls: list[tuple[str, dict[str, Any], str | None]] = []
        self.card_calls: list[tuple[str, str | None]] = []
        self.forbidden = False

    async def get_card(
        self, agent_id: str, *, client_host: str | None = None
    ) -> dict[str, Any] | None:
        self.card_calls.append((agent_id, client_host))
        if self.forbidden:
            raise A2ABridgeForbiddenError("forbidden")
        if agent_id == "missing":
            return None
        return self.card

    async def handle_jsonrpc(
        self,
        agent_id: str,
        body: dict[str, Any],
        *,
        client_host: str | None = None,
    ) -> dict[str, Any]:
        if self.forbidden:
            raise A2ABridgeForbiddenError("forbidden")
        self.calls.append((agent_id, body, client_host))
        return {"jsonrpc": "2.0", "id": body.get("id"), "result": {"agent": agent_id}}


def _app(bridge: Any = ...) -> FastAPI:
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    if bridge is None:
        return app
    app.state.a2a_bridge_service = FakeBridgeService() if bridge is ... else bridge
    return app


def _client(app: FastAPI, *, host: str = "127.0.0.1") -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=(host, 12345)),
        base_url="http://test",
    )


@pytest.mark.parametrize(
    "suffix",
    [".well-known/agent-card.json", ".well-known/agent.json"],
)
async def test_card_routes_return_the_agent_card(suffix: str) -> None:
    async with _client(_app()) as client:
        response = await client.get(f"/api/v1/a2a/bridge/agent-1/{suffix}")

    assert response.status_code == 200
    assert response.json() == {"name": "Kimi — Dev"}


@pytest.mark.parametrize(
    "suffix",
    [".well-known/agent-card.json", ".well-known/agent.json"],
)
async def test_card_routes_return_404_for_unknown_agent(suffix: str) -> None:
    async with _client(_app()) as client:
        response = await client.get(f"/api/v1/a2a/bridge/missing/{suffix}")

    assert response.status_code == 404
    assert response.json() == {"detail": "Agent card not found"}


@pytest.mark.parametrize(
    "suffix",
    [".well-known/agent-card.json", ".well-known/agent.json"],
)
async def test_card_routes_return_403_for_non_loopback_client(suffix: str) -> None:
    bridge = FakeBridgeService()
    bridge.forbidden = True

    async with _client(_app(bridge), host="203.0.113.5") as client:
        response = await client.get(f"/api/v1/a2a/bridge/agent-1/{suffix}")

    assert response.status_code == 403
    assert response.json() == {"detail": "A2A bridge is only reachable from loopback"}


async def test_card_route_passes_loopback_client_host_to_service() -> None:
    bridge = FakeBridgeService()

    async with _client(_app(bridge)) as client:
        response = await client.get(
            "/api/v1/a2a/bridge/agent-1/.well-known/agent-card.json"
        )

    assert response.status_code == 200
    assert bridge.card_calls == [("agent-1", "127.0.0.1")]


async def test_jsonrpc_post_passes_loopback_client_host() -> None:
    bridge = FakeBridgeService()
    body = {"jsonrpc": "2.0", "id": 7, "method": "GetTask", "params": {"id": "t"}}

    async with _client(_app(bridge)) as client:
        response = await client.post("/api/v1/a2a/bridge/agent-1", json=body)

    assert response.status_code == 200
    assert response.json() == {
        "jsonrpc": "2.0",
        "id": 7,
        "result": {"agent": "agent-1"},
    }
    assert bridge.calls == [("agent-1", body, "127.0.0.1")]


async def test_jsonrpc_post_returns_403_when_service_forbids_host() -> None:
    bridge = FakeBridgeService()
    bridge.forbidden = True

    async with _client(_app(bridge), host="203.0.113.5") as client:
        response = await client.post(
            "/api/v1/a2a/bridge/agent-1",
            json={"jsonrpc": "2.0", "id": 1, "method": "GetTask"},
        )

    assert response.status_code == 403
    assert response.json() == {"detail": "A2A bridge is only reachable from loopback"}


async def test_jsonrpc_post_reports_parse_error() -> None:
    async with _client(_app()) as client:
        response = await client.post("/api/v1/a2a/bridge/agent-1", content=b"{not json")

    assert response.status_code == 200
    assert response.json() == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32700, "message": "Parse error"},
    }


async def test_jsonrpc_post_reports_non_object_body() -> None:
    async with _client(_app()) as client:
        response = await client.post("/api/v1/a2a/bridge/agent-1", content=b"[1, 2]")

    assert response.status_code == 200
    assert response.json() == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32600, "message": "Invalid Request"},
    }


async def test_jsonrpc_post_rejects_declared_oversized_body() -> None:
    async with _client(_app()) as client:
        response = await client.post(
            "/api/v1/a2a/bridge/agent-1",
            content=b"{}",
            headers={"content-length": str(MAX_BODY_BYTES + 1)},
        )

    assert response.status_code == 413
    assert response.json() == {"detail": "Payload too large"}


async def test_jsonrpc_post_rejects_invalid_declared_length() -> None:
    async with _client(_app()) as client:
        response = await client.post(
            "/api/v1/a2a/bridge/agent-1",
            content=b"{}",
            headers={"content-length": "abc"},
        )

    assert response.status_code == 400
    assert response.json() == {"detail": "Invalid Content-Length"}


async def test_jsonrpc_post_rejects_streamed_oversized_body() -> None:
    async def chunks():
        for _ in range(5):
            yield b"x" * (256 * 1024)

    async with _client(_app()) as client:
        response = await client.post("/api/v1/a2a/bridge/agent-1", content=chunks())

    assert response.status_code == 413
    assert response.json() == {"detail": "Payload too large"}


async def test_routes_return_503_when_bridge_is_not_bound() -> None:
    async with _client(_app(bridge=None)) as client:
        card = await client.get(
            "/api/v1/a2a/bridge/agent-1/.well-known/agent-card.json"
        )
        post = await client.post("/api/v1/a2a/bridge/agent-1", json={})

    assert card.status_code == 503
    assert post.status_code == 503
    assert card.json() == {"detail": "A2A bridge is unavailable"}
