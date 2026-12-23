"""In-process A2A 1.0 agent used to drive adapter tests over the real wire.

This is a protocol double, not an SDK server: it implements the JSON-RPC
binding and SSE framing from the A2A 1.0 specification directly, so adapter
tests validate Hybro against the protocol rather than against the SDK's own
interpretation of it.

It is mounted on an ``httpx.AsyncClient`` through ``ASGITransport``, which the
adapter's bounded clients are pointed at via monkeypatch.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from uuid import uuid4

import httpx
from google.protobuf.json_format import MessageToDict
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from tests.fakes.a2a_v1 import make_agent_card

_SEND = "SendMessage"
_STREAM = "SendStreamingMessage"
_GET_TASK = "GetTask"
_CANCEL_TASK = "CancelTask"


class A2A10AgentStub:
    """Scriptable 1.0 agent.

    ``frames`` is the ordered list of stream frames returned by
    ``SendStreamingMessage``; ``send_result`` is the single frame returned by
    ``SendMessage``. Both are plain 1.0 JSON payloads, e.g.
    ``{"task": {...}}`` or ``{"statusUpdate": {...}}``.

    ``send_error`` and ``stream_error`` answer the blocking and the streaming
    send with a JSON-RPC error. ``card_bytes`` serves the card as these raw
    bytes. ``card_failures`` fails that many card fetches first, each with an
    HTTP status or, for ``"transport"``, a connection error (only through
    ``transport()``). ``gate``, when set, holds every send's answer until the
    test sets it, and ``card_gate`` every card. ``send_count`` counts the sends
    that reached the agent.

    ``script`` has one entry for each send, in order, before ``frames`` and
    ``send_result`` apply again: the frames of a stream (one may be an
    ``{"error": ...}``), whose last one answers a blocking send; a JSON-RPC ``{"error": ...}``; or an exception, which breaks
    the connection after the agent took the message. ``messages`` is every message
    the agent got.

    ``task_answers`` has for a task id what each ``GetTask`` of it answers, in order,
    the last one again and again: a task, a JSON-RPC ``{"error": ...}``, a whole
    HTTP response or an exception. ``task_payload`` answers for the other tasks. ``read_gate``, when set,
    holds every ``GetTask`` that arrived. ``reads`` has the parameters of each.
    """

    def __init__(
        self,
        *,
        frames: list[dict[str, Any]] | None = None,
        send_result: dict[str, Any] | None = None,
        send_error: dict[str, Any] | None = None,
        stream_error: dict[str, Any] | None = None,
        card: Any | None = None,
        card_bytes: bytes | None = None,
        card_path_status: dict[str, int] | None = None,
        card_failures: list[int | str] | None = None,
        task_payload: dict[str, Any] | None = None,
        cancel_error: dict[str, Any] | None = None,
        gate: asyncio.Event | None = None,
        script: list[list[dict[str, Any]] | dict[str, Any] | Exception] | None = None,
    ) -> None:
        self.frames = frames or []
        self.send_result = send_result
        self.send_error = send_error
        self.stream_error = stream_error
        self.card = card or make_agent_card(capabilities={"streaming": True})
        self.card_bytes = card_bytes
        self.card_path_status = card_path_status or {}
        self.card_failures = list(card_failures or [])
        self.task_payload = task_payload
        self.cancel_error = cancel_error
        self.gate = gate
        self.card_gate: asyncio.Event | None = None
        self.script = list(script or [])
        self.task_answers: dict[str, list[Any]] = {}
        self.read_gate: asyncio.Event | None = None
        self.send_count = 0

        self.requests: list[dict[str, Any]] = []
        self.request_headers: list[dict[str, str]] = []
        self.card_requests: list[str] = []

        self.app = Starlette(
            routes=[
                Route(
                    "/.well-known/agent-card.json",
                    self._card,
                    methods=["GET"],
                ),
                Route("/.well-known/agent.json", self._card, methods=["GET"]),
                Route("/", self._rpc, methods=["POST"]),
                Route("/a2a", self._rpc, methods=["POST"]),
            ]
        )

    # -- endpoints ---------------------------------------------------------

    async def _card(self, request: Request) -> Any:
        self.card_requests.append(request.url.path)
        if self.card_gate is not None:
            await self.card_gate.wait()
        if self.card_failures and isinstance(self.card_failures[0], int):
            return JSONResponse(
                {"error": "unavailable"}, status_code=self.card_failures.pop(0)
            )
        status = self.card_path_status.get(request.url.path, 200)
        if status != 200:
            return JSONResponse({"error": "not found"}, status_code=status)
        if self.card_bytes is not None:
            return Response(self.card_bytes, media_type="application/json")
        return JSONResponse(MessageToDict(self.card))

    def transport(self) -> httpx.AsyncBaseTransport:
        """The stub as a transport, raising its scripted connection errors."""
        return _StubTransport(self)

    async def _rpc(self, request: Request) -> Any:
        body = await request.json()
        self.requests.append(body)
        self.request_headers.append(dict(request.headers))

        method = body.get("method")
        request_id = body.get("id")
        if request.headers.get("a2a-version") != "1.0":
            return self._error(
                request_id, -32009, "VERSION_NOT_SUPPORTED", "missing A2A-Version"
            )
        if method in (_STREAM, _SEND):
            return await self._send(method, request_id)
        if method == _GET_TASK:
            return await self._get_task(request_id, body["params"]["id"])
        if method == _CANCEL_TASK:
            if self.cancel_error is not None:
                return JSONResponse(
                    {"jsonrpc": "2.0", "id": request_id, "error": self.cancel_error}
                )
            return JSONResponse(
                {"jsonrpc": "2.0", "id": request_id, "result": self.task_payload}
            )
        return self._error(request_id, -32601, "Method not found")

    async def _get_task(self, request_id: Any, task_id: str) -> Any:
        if self.read_gate is not None:
            await self.read_gate.wait()
        answer = self.task_payload
        if answers := self.task_answers.get(task_id):
            answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, Response):
            return answer
        if answer is None:
            return self._error(request_id, -32001, "TASK_NOT_FOUND")
        if "error" not in answer:
            answer = {"result": answer}
        return JSONResponse({"jsonrpc": "2.0", "id": request_id, **answer})

    async def _send(self, method: str, request_id: Any) -> Any:
        self.send_count += 1
        if self.gate is not None:
            await self.gate.wait()
        error = self.stream_error if method == _STREAM else self.send_error
        frames, result = self.frames, self.send_result
        if self.script:
            entry = self.script.pop(0)
            if isinstance(entry, Exception):
                raise entry
            if isinstance(entry, dict):
                error = entry["error"]
            else:
                frames, result = entry, entry[-1]
        if error is not None:
            return JSONResponse({"jsonrpc": "2.0", "id": request_id, "error": error})
        if method == _STREAM:
            return StreamingResponse(
                self._sse(request_id, frames), media_type="text/event-stream"
            )
        return JSONResponse({"jsonrpc": "2.0", "id": request_id, "result": result})

    @staticmethod
    async def _sse(request_id: Any, frames: list[dict[str, Any]]):
        for frame in frames:
            answer = frame if "error" in frame else {"result": frame}
            payload = {"jsonrpc": "2.0", "id": request_id, **answer}
            yield f"data: {json.dumps(payload)}\n\n"

    @staticmethod
    def _error(
        request_id: Any, code: int, reason: str, message: str = ""
    ) -> JSONResponse:
        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {
                    "code": code,
                    "message": message or reason,
                    "data": [
                        {
                            "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                            "reason": reason,
                            "domain": "a2a-protocol.org",
                        }
                    ],
                },
            }
        )

    # -- helpers -----------------------------------------------------------

    @property
    def canceled_task_ids(self) -> list[str]:
        """The task of each ``CancelTask`` the agent received, in order."""
        return [
            body["params"]["id"]
            for body in self.requests
            if body.get("method") == _CANCEL_TASK
        ]

    @property
    def reads(self) -> list[dict[str, Any]]:
        return [
            body["params"] for body in self.requests if body.get("method") == _GET_TASK
        ]

    @property
    def messages(self) -> list[dict[str, Any]]:
        return [
            body["params"]["message"]
            for body in self.requests
            if body.get("method") in (_SEND, _STREAM)
        ]

    def last_message(self) -> dict[str, Any]:
        assert self.requests, "no request reached the agent"
        return self.requests[-1]["params"]["message"]


class _StubTransport(httpx.AsyncBaseTransport):
    def __init__(self, stub: A2A10AgentStub) -> None:
        self._stub = stub
        self._asgi = httpx.ASGITransport(app=stub.app)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        failures = self._stub.card_failures
        if (
            request.url.path.startswith("/.well-known/")
            and failures
            and failures[0] == "transport"
        ):
            failures.pop(0)
            self._stub.card_requests.append(request.url.path)
            raise httpx.ConnectError("connection refused", request=request)
        return await self._asgi.handle_async_request(request)


def completed_task_payload(
    *,
    task_id: str = "task-1",
    context_id: str = "ctx-1",
    text: str = "done",
    artifacts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """A 1.0 task frame in the completed state."""
    return {
        "id": task_id,
        "contextId": context_id,
        "status": {
            "state": "TASK_STATE_COMPLETED",
            "message": {
                "messageId": "status-msg",
                "role": "ROLE_AGENT",
                "parts": [{"text": text, "mediaType": "text/plain"}],
            },
        },
        "artifacts": artifacts
        if artifacts is not None
        else [
            {
                "artifactId": "art-1",
                "name": "response",
                "parts": [{"text": text, "mediaType": "text/plain"}],
            }
        ],
    }


def input_required_task_payload(
    *,
    task_id: str = "task-1",
    context_id: str = "ctx-1",
    question: str = "Which city?",
    metadata: dict[str, Any] | None = None,
    state: str = "TASK_STATE_INPUT_REQUIRED",
    message_id: str | None = "status-msg",
) -> dict[str, Any]:
    """A 1.0 task frame paused for human input, carrying HITL metadata."""
    message: dict[str, Any] = {
        "role": "ROLE_AGENT",
        "parts": [{"text": question, "mediaType": "text/plain"}],
    }
    if message_id is not None:
        message["messageId"] = message_id
    if metadata:
        message["metadata"] = metadata
    return {
        "id": task_id,
        "contextId": context_id,
        "status": {"state": state, "message": message},
    }


def text_status_update(
    *,
    task_id: str = "task-1",
    context_id: str = "ctx-1",
    state: str = "TASK_STATE_WORKING",
    text: str | None = None,
) -> dict[str, Any]:
    status: dict[str, Any] = {"state": state}
    if text is not None:
        status["message"] = {
            "messageId": "status-msg",
            "role": "ROLE_AGENT",
            "parts": [{"text": text, "mediaType": "text/plain"}],
        }
    return {"taskId": task_id, "contextId": context_id, "status": status}


def text_artifact_update(
    *,
    task_id: str = "task-1",
    context_id: str = "ctx-1",
    artifact_id: str = "art-1",
    name: str = "response",
    text: str = "chunk",
    append: bool = False,
    last_chunk: bool = True,
) -> dict[str, Any]:
    return {
        "taskId": task_id,
        "contextId": context_id,
        "append": append,
        "lastChunk": last_chunk,
        "artifact": {
            "artifactId": artifact_id,
            "name": name,
            "parts": [{"text": text, "mediaType": "text/plain"}],
        },
    }


def new_message_id() -> str:
    return uuid4().hex


__all__ = [
    "A2A10AgentStub",
    "completed_task_payload",
    "input_required_task_payload",
    "new_message_id",
    "text_artifact_update",
    "text_status_update",
]
