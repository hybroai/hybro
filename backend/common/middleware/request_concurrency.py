"""Fail-fast, per-worker admission for one HTTP endpoint."""

import re
from collections.abc import Awaitable, Callable

from starlette._utils import get_route_path
from starlette.types import ASGIApp, Receive, Scope, Send

# Runs before admission on a matched request: a response to send instead, or
# ``None`` to admit it. It reads only the scope, never the body.
AdmissionCheck = Callable[[Scope], Awaitable[ASGIApp | None]]


class RequestConcurrencyLimitMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        *,
        path: str,
        max_concurrent: int,
        method: str = "POST",
        include_subpaths: bool = False,
        path_pattern: str | None = None,
        check: AdmissionCheck | None = None,
    ) -> None:
        self.app = app
        self.check = check
        self.path = path.rstrip("/")
        self.path_pattern = re.compile(path_pattern) if path_pattern else None
        self.max_concurrent = max_concurrent
        self.method = method
        # Subpaths share one admission pool, for routes with path parameters.
        self.include_subpaths = include_subpaths
        self._active = 0

    def _matches(self, route_path: str) -> bool:
        route_path = route_path.rstrip("/")
        if self.path_pattern is not None:
            return bool(self.path_pattern.fullmatch(route_path))
        return route_path == self.path or (
            self.include_subpaths and route_path.startswith(f"{self.path}/")
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or scope.get("method") != self.method
            or not self._matches(get_route_path(scope))
        ):
            await self.app(scope, receive, send)
            return

        # A refused request takes no slot, and no byte of its body is read.
        if self.check is not None:
            refusal = await self.check(scope)
            if refusal is not None:
                await refusal(scope, receive, send)
                return

        # No await between checking and taking a slot: admission is atomic on
        # the worker's event loop, with no waiting requests or shared app state.
        if self._active >= self.max_concurrent:
            body = b'{"detail":"Too many concurrent requests"}'
            await send(
                {
                    "type": "http.response.start",
                    "status": 429,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode()),
                        (b"retry-after", b"1"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return

        self._active += 1
        try:
            await self.app(scope, receive, send)
        finally:
            self._active -= 1
