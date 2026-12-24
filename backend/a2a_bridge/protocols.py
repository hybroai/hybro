from __future__ import annotations

from typing import Protocol

from common.protocols import JsonValue

__all__ = ["A2ABridgeForbiddenError", "A2ABridgeService"]


class A2ABridgeForbiddenError(Exception):
    """The caller is outside the loopback-only bridge ingress."""


class A2ABridgeService(Protocol):
    async def get_card(
        self, agent_id: str, *, client_host: str | None = None
    ) -> dict[str, JsonValue] | None: ...

    async def handle_jsonrpc(
        self,
        agent_id: str,
        body: dict[str, JsonValue],
        *,
        client_host: str | None = None,
    ) -> dict[str, JsonValue]: ...
