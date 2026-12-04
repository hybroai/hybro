"""Refuse a request whose decoded path contains a control character.

uvicorn percent-decodes the request path, so ``/sessions/messages%0A`` reaches
the app as ``/sessions/messages\\n``. The checks keyed on a path (the
concurrency pools, the body limits, the cross-site check) compare it exactly
and would miss such a path, while a route pattern ending in ``$`` still
matches before a final newline. No route has a control character in its path,
so the request is refused before any of them runs.

Only ``http`` scopes are checked: the backend has no WebSocket route, and none
of those checks applies to a WebSocket scope.
"""

from __future__ import annotations

import re

from starlette.types import ASGIApp, Receive, Scope, Send

# U+0000 to U+001F and U+007F.
_CONTROL_CHARACTER = re.compile(r"[\x00-\x1f\x7f]")
_REFUSAL = (
    b'{"detail":{"code":"invalid_path",'
    b'"message":"The request path contains a control character."}}'
)


def printable_path(path: str) -> str:
    """``path`` with each control character spelled out as ``\\xNN``."""
    return _CONTROL_CHARACTER.sub(lambda match: f"\\x{ord(match[0]):02x}", path)


class ControlCharacterPathMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and _CONTROL_CHARACTER.search(scope["path"]):
            # Answered without reading the body.
            await send(
                {
                    "type": "http.response.start",
                    "status": 400,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(_REFUSAL)).encode()),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": _REFUSAL})
            return
        await self.app(scope, receive, send)


__all__ = ["ControlCharacterPathMiddleware", "printable_path"]
