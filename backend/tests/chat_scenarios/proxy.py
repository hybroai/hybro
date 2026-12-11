"""The rig's fault proxy: the app's own-port origin, in the test's loop.

The app's bundled orchestrator calls its Client API through this proxy
(``serve.py --orchestrator-origin``). Each connection carries one request:
the proxy reads its head, answers it with a ``Fault`` whose method and path
match, or else forwards it to the app with ``Connection: close`` and pipes
the answer back, an event stream included. When the app does not accept the
connection (it is down or not yet listening), the proxy resets the client's
connection instead of answering, so the client's ``/health`` probe never
takes the proxy for a listener.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

_HEAD_LIMIT = 64 * 1024
_REASONS = {
    200: "OK",
    401: "Unauthorized",
    404: "Not Found",
    409: "Conflict",
    422: "Unprocessable Entity",
    429: "Too Many Requests",
    500: "Internal Server Error",
    502: "Bad Gateway",
    503: "Service Unavailable",
}


@dataclass
class Fault:
    """Answer requests whose method is ``method`` and whose path matches
    ``path`` (a regular expression, matched whole) with ``status`` and
    ``body`` as JSON; ``reset`` resets the connection instead; ``hold``
    holds the request until the event is set, then passes it on. ``times``
    bounds how many requests it answers (``None``: every one)."""

    method: str
    path: str
    status: int = 503
    body: Any = None
    headers: dict[str, str] = field(default_factory=dict)
    reset: bool = False
    hold: asyncio.Event | None = None
    times: int | None = None
    hits: int = 0

    def matches(self, method: str, path: str) -> bool:
        if self.times is not None and self.hits >= self.times:
            return False
        return method == self.method and re.fullmatch(self.path, path) is not None


def coded(status: int, code: str, **headers: str) -> dict[str, Any]:
    """A Client API refusal's ``status``, ``body`` and ``headers``."""

    return {
        "status": status,
        "body": {"detail": {"code": code, "message": "refused by the rig"}},
        "headers": headers,
    }


class FaultProxy:
    def __init__(self, upstream_port: int, port: int) -> None:
        self.upstream_port = upstream_port
        self.port = port
        self.faults: list[Fault] = []
        # Every request seen, as (method, path), faulted or not.
        self.requests: list[tuple[str, str]] = []
        self._server: asyncio.Server | None = None
        self._connections: set[asyncio.Task[None]] = set()

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", self.port)

    async def stop(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.close()
        for task in list(self._connections):
            task.cancel()
        if self._connections:
            await asyncio.wait(set(self._connections))
        if server is not None:
            with contextlib.suppress(Exception):
                await server.wait_closed()

    def add(self, fault: Fault) -> Fault:
        self.faults.append(fault)
        return fault

    def clear(self) -> None:
        self.faults.clear()

    def own_requests(self) -> list[tuple[str, str]]:
        """The requests the app's orchestrator made: its ``/health`` probe
        and its Client API calls. Something outside the rig may knock on the
        proxy's port too (an agent-card fetch from a port scan); those are
        left out."""

        return [
            (method, path)
            for method, path in self.requests
            if path == "/health" or path.startswith("/api/")
        ]

    def seen(self, method: str, path: str) -> int:
        return sum(
            1
            for seen_method, seen_path in self.requests
            if seen_method == method and re.fullmatch(path, seen_path)
        )

    # -- connections -------------------------------------------------------------

    async def _accept(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._connections.add(task)
        try:
            await self._serve(reader, writer)
        except (asyncio.CancelledError, ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            self._connections.discard(task)
            with contextlib.suppress(Exception):
                writer.close()

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
        except (asyncio.LimitOverrunError, asyncio.IncompleteReadError):
            return
        if len(head) > _HEAD_LIMIT:
            return
        request_line, _, rest = head.partition(b"\r\n")
        method, target, _version = request_line.decode("latin-1").split(" ", 2)
        path = urlsplit(target).path
        self.requests.append((method, path))
        fault = next((f for f in self.faults if f.matches(method, path)), None)
        if fault is not None and fault.hold is not None:
            fault.hits += 1
            await fault.hold.wait()
        elif fault is not None:
            fault.hits += 1
            await _drain_body(reader, rest)
            if fault.reset:
                writer.transport.abort()
                return
            writer.write(_response(fault))
            await writer.drain()
            return
        try:
            up_reader, up_writer = await asyncio.open_connection(
                "127.0.0.1", self.upstream_port
            )
        except OSError:
            # No listener behind the proxy: refuse, never answer.
            writer.transport.abort()
            return
        try:
            up_writer.write(request_line + b"\r\n" + _close_headers(rest))
            await up_writer.drain()
            upload = asyncio.ensure_future(_pipe(reader, up_writer))
            try:
                await _pipe(up_reader, writer)
            finally:
                upload.cancel()
                await asyncio.wait({upload})
        finally:
            with contextlib.suppress(Exception):
                up_writer.close()


def _close_headers(rest: bytes) -> bytes:
    """The request's header block with ``Connection: close``."""

    lines = [
        line
        for line in rest.split(b"\r\n")
        if line and not line.lower().startswith(b"connection:")
    ]
    lines.append(b"Connection: close")
    return b"\r\n".join(lines) + b"\r\n\r\n"


async def _drain_body(reader: asyncio.StreamReader, rest: bytes) -> None:
    for line in rest.split(b"\r\n"):
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"content-length":
            length = int(value.strip() or b"0")
            if length:
                with contextlib.suppress(asyncio.IncompleteReadError):
                    await reader.readexactly(length)
            return


async def _pipe(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
    while True:
        chunk = await source.read(65536)
        if not chunk:
            return
        sink.write(chunk)
        await sink.drain()


def _response(fault: Fault) -> bytes:
    body = b"" if fault.body is None else json.dumps(fault.body).encode()
    headers = {
        "Content-Type": "application/json",
        "Content-Length": str(len(body)),
        "Connection": "close",
        **fault.headers,
    }
    reason = _REASONS.get(fault.status, "Status")
    lines = [f"HTTP/1.1 {fault.status} {reason}"]
    lines += [f"{name}: {value}" for name, value in headers.items()]
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body


__all__ = ["Fault", "FaultProxy", "coded"]
