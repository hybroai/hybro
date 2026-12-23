from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse


class RuntimeHealthCheck:
    def __init__(self, *, compute_health_status: Callable[..., dict[str, Any]]) -> None:
        self._compute_health_status = compute_health_status

    async def check(self, request: Request) -> JSONResponse:
        result = self._compute_health_status(
            agent_search_index_ready=bool(
                getattr(request.app.state, "agent_search_index_ready", False)
            ),
        )
        return JSONResponse(content=result["body"], status_code=result["status_code"])


__all__ = ["RuntimeHealthCheck"]
