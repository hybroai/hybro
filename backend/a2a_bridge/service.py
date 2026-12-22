from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from a2a_bridge.harnessrouter_client import HarnessRouterClient, HarnessRouterError
from a2a_bridge.models import (
    STATE_CANCELED,
    STATE_COMPLETED,
    STATE_FAILED,
    STATE_SUBMITTED,
    STATE_WORKING,
    TERMINAL_TASK_STATES,
)
from a2a_bridge.protocols import A2ABridgeForbiddenError
from a2a_bridge.repository import A2ABridgeRepository
from common.protocols import JsonValue
from common.utils.time import ensure_utc, utcnow

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})
_JSONRPC_VERSION = "2.0"

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
AGENT_NOT_FOUND = -32000
TASK_NOT_FOUND = -32001
TASK_NOT_CANCELABLE = -32002

_PROTO_STATE_BY_INTERNAL_STATE = {
    STATE_SUBMITTED: "TASK_STATE_SUBMITTED",
    STATE_WORKING: "TASK_STATE_WORKING",
    STATE_COMPLETED: "TASK_STATE_COMPLETED",
    STATE_FAILED: "TASK_STATE_FAILED",
    STATE_CANCELED: "TASK_STATE_CANCELED",
}


class BridgeService:
    """JSON-RPC surface and HarnessRouter task tracking for bridged agents."""

    def __init__(
        self,
        repository: A2ABridgeRepository,
        agent_repository: Any,
        client: HarnessRouterClient,
        *,
        require_loopback: bool = True,
        blocking_timeout_seconds: float = 30.0,
        poll_interval_seconds: float = 1.0,
    ) -> None:
        self._repository = repository
        self._agents = agent_repository
        self._client = client
        self._require_loopback = require_loopback
        self._blocking_timeout_seconds = blocking_timeout_seconds
        self._poll_interval_seconds = poll_interval_seconds

    async def get_card(self, agent_id: str) -> dict[str, JsonValue] | None:
        doc = await self._bridge_agent(agent_id)
        if doc is None:
            return None
        return dict(doc.get("agent_card") or {})

    async def handle_jsonrpc(
        self,
        agent_id: str,
        body: dict[str, JsonValue],
        *,
        client_host: str | None = None,
    ) -> dict[str, JsonValue]:
        if self._require_loopback and client_host not in _LOOPBACK_HOSTS:
            raise A2ABridgeForbiddenError("A2A bridge is only reachable from loopback")
        request_id, envelope_error, method, params = _parse_request(body)
        if envelope_error is not None:
            return _error(request_id, envelope_error[0], envelope_error[1])
        if method == "SendMessage":
            handler = self._message_send
        elif method == "GetTask":
            handler = self._tasks_get
        elif method == "CancelTask":
            handler = self._tasks_cancel
        else:
            return _error(request_id, METHOD_NOT_FOUND, "Method not found")
        if params is None:
            return _error(request_id, INVALID_PARAMS, "Invalid params")
        result = await handler(agent_id, params)
        if isinstance(result, tuple):
            code, message = result
            return _error(request_id, code, message)
        if method == "SendMessage":
            return _success(request_id, {"task": result})
        return _success(request_id, result)

    async def _bridge_agent(self, agent_id: str) -> dict[str, Any] | None:
        doc = await self._agents.get_by_id(agent_id)
        if not isinstance(doc, dict):
            return None
        if doc.get("agent_status") != "active":
            return None
        bridge = doc.get("bridge")
        if not isinstance(bridge, dict) or bridge.get("kind") != "harness":
            return None
        if not isinstance(bridge.get("harness_id"), str) or not bridge["harness_id"]:
            return None
        return doc

    async def _message_send(
        self, agent_id: str, params: dict[str, Any]
    ) -> dict[str, Any] | tuple[int, str]:
        doc = await self._bridge_agent(agent_id)
        if doc is None:
            return (AGENT_NOT_FOUND, "Agent not found")
        message = params.get("message")
        text = _extract_message_text(message)
        if text is None:
            return (INVALID_PARAMS, "Invalid params")
        context_id, context_error = await self._resolve_context_id(agent_id, message)
        if context_error is not None or context_id is None:
            return context_error or (INVALID_PARAMS, "Invalid params")
        existing = await self._repository.get_context(context_id)
        if existing is not None and existing.get("agent_id") != agent_id:
            return (INVALID_PARAMS, "Context belongs to another agent")
        harness_id = str(doc["bridge"]["harness_id"])
        if existing is None:
            await self._repository.create_context(
                context_id,
                agent_id=agent_id,
                harness_id=harness_id,
            )
        seq = await self._repository.bump_seq(context_id)
        task_id = uuid4().hex
        now = utcnow()
        document = {
            "task_id": task_id,
            "seq": seq,
            "context_id": context_id,
            "agent_id": agent_id,
            "harness_id": harness_id,
            "message_text": text,
            "state": STATE_SUBMITTED,
            "c1_response_id": None,
            "cancel_requested": False,
            "result_text": None,
            "error": None,
            "attempts": 0,
            "not_before": None,
            "created_at": now,
            "updated_at": now,
        }
        await self._repository.create_task(document)
        if _blocking(params):
            task = await self._wait_for_task(task_id)
        else:
            task = document
        return _task_view(task)

    async def _resolve_context_id(
        self, agent_id: str, message: Any
    ) -> tuple[str | None, tuple[int, str] | None]:
        task_id = message.get("taskId") if isinstance(message, dict) else None
        if task_id is None:
            context_id = _context_id(message)
            if context_id is None:
                return None, (INVALID_PARAMS, "Invalid params")
            return context_id, None
        if not isinstance(task_id, str) or not task_id:
            return None, (INVALID_PARAMS, "Invalid params")
        task = await self._repository.get_task(task_id)
        if task is None or task.get("agent_id") != agent_id:
            return None, (TASK_NOT_FOUND, "Task not found")
        task_context_id = task.get("context_id")
        if not isinstance(task_context_id, str) or not task_context_id:
            return None, (INVALID_PARAMS, "Invalid params")
        if (
            message.get("contextId") is not None
            and message["contextId"] != task_context_id
        ):
            return None, (INVALID_PARAMS, "Task does not belong to the given context")
        return task_context_id, None

    async def _wait_for_task(self, task_id: str) -> dict[str, Any]:
        deadline = time.monotonic() + self._blocking_timeout_seconds
        task: dict[str, Any] | None = None
        while True:
            task = await self._repository.get_task(task_id)
            if task is None:
                break
            if task.get("state") in TERMINAL_TASK_STATES:
                break
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(self._poll_interval_seconds)
        return task or _vanished_task(task_id)

    async def _owned_task(
        self, agent_id: str, params: dict[str, Any]
    ) -> dict[str, Any] | tuple[int, str]:
        task_id = params.get("id")
        if not isinstance(task_id, str) or not task_id:
            return (INVALID_PARAMS, "Invalid params")
        task = await self._repository.get_task(task_id)
        if task is None or task.get("agent_id") != agent_id:
            return (TASK_NOT_FOUND, "Task not found")
        return task

    async def _tasks_get(
        self, agent_id: str, params: dict[str, Any]
    ) -> dict[str, Any] | tuple[int, str]:
        task = await self._owned_task(agent_id, params)
        if isinstance(task, tuple):
            return task
        refreshed = await self.refresh_task(task)
        return _task_view(refreshed)

    async def _tasks_cancel(
        self, agent_id: str, params: dict[str, Any]
    ) -> dict[str, Any] | tuple[int, str]:
        task = await self._owned_task(agent_id, params)
        if isinstance(task, tuple):
            return task
        if task.get("state") in TERMINAL_TASK_STATES:
            return (
                TASK_NOT_CANCELABLE,
                "Task is in a terminal state and cannot be canceled",
            )
        now = utcnow()
        response_id = task.get("c1_response_id")
        if task.get("state") == STATE_SUBMITTED or not response_id:
            updated = await self._update_task(
                task,
                {
                    "state": STATE_CANCELED,
                    "cancel_requested": True,
                    "error": "Canceled",
                    "updated_at": now,
                },
            )
            return _task_view(updated)
        updated = await self._update_task(
            task, {"cancel_requested": True, "updated_at": now}
        )
        try:
            await self._client.cancel_response(str(response_id))
        except HarnessRouterError:
            refreshed = await self.refresh_task(updated)
            return _task_view(refreshed)
        canceled = await self._update_task(
            updated,
            {
                "state": STATE_CANCELED,
                "error": "Canceled",
                "updated_at": utcnow(),
            },
        )
        return _task_view(canceled)

    async def refresh_task(self, task: dict[str, Any]) -> dict[str, Any]:
        if task.get("state") in TERMINAL_TASK_STATES:
            return task
        response_id = task.get("c1_response_id")
        if not response_id:
            return task
        try:
            response = await self._client.get_response(str(response_id))
        except HarnessRouterError as exc:
            if exc.status_code == 404:
                return await self._update_task(
                    task,
                    {
                        "state": STATE_FAILED,
                        "error": "HarnessRouter response not found",
                        "updated_at": utcnow(),
                    },
                )
            return task
        updates = _response_updates(task, response)
        if not updates:
            return task
        return await self._update_task(task, updates)

    async def _update_task(
        self, task: dict[str, Any], updates: dict[str, Any]
    ) -> dict[str, Any]:
        task_id = str(task["task_id"])
        await self._repository.update_task(task_id, updates)
        return {**task, **updates}


def _parse_request(
    body: Any,
) -> tuple[Any, tuple[int, str] | None, str, dict[str, Any] | None]:
    if not isinstance(body, dict):
        return None, (INVALID_REQUEST, "Invalid Request"), "", {}
    request_id = body.get("id")
    if body.get("jsonrpc") != _JSONRPC_VERSION:
        return request_id, (INVALID_REQUEST, "Invalid Request"), "", {}
    method = body.get("method")
    if not isinstance(method, str):
        return request_id, (INVALID_REQUEST, "Invalid Request"), "", {}
    raw_params = body.get("params")
    if raw_params is None:
        return request_id, None, method, {}
    if not isinstance(raw_params, dict):
        return request_id, None, method, None
    return request_id, None, method, raw_params


def _success(request_id: JsonValue, result: Any) -> dict[str, JsonValue]:
    return {"jsonrpc": _JSONRPC_VERSION, "id": request_id, "result": result}


def _error(request_id: JsonValue, code: int, message: str) -> dict[str, JsonValue]:
    return {
        "jsonrpc": _JSONRPC_VERSION,
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes"}
    return bool(value)


def _blocking(params: dict[str, Any]) -> bool:
    configuration = params.get("configuration")
    if not isinstance(configuration, dict):
        return True
    return not _truthy(configuration.get("returnImmediately"))


def _extract_message_text(message: Any) -> str | None:
    if not isinstance(message, dict):
        return None
    parts = message.get("parts")
    if not isinstance(parts, list):
        return None
    pieces: list[str] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        text = part.get("text")
        if isinstance(text, str):
            pieces.append(text)
    joined = "\n".join(pieces)
    return joined if joined.strip() else None


def _context_id(message: Any) -> str | None:
    raw: Any = None
    if isinstance(message, dict) and message.get("contextId") is not None:
        raw = message.get("contextId")
    if raw is None:
        return uuid4().hex
    if not isinstance(raw, str) or not raw.strip():
        return None
    return raw


def _extract_output_text(response: dict[str, Any]) -> str | None:
    output = response.get("output")
    if not isinstance(output, list):
        return None
    blocks: list[str] = []
    for item in output:
        if not isinstance(item, dict):
            continue
        content = item.get("content")
        if not isinstance(content, list):
            continue
        pieces: list[str] = []
        for piece in content:
            if not isinstance(piece, dict):
                continue
            if piece.get("type") not in {"output_text", "text"}:
                continue
            text = piece.get("text")
            if isinstance(text, str):
                pieces.append(text)
        block = "".join(pieces)
        if block:
            blocks.append(block)
    joined = "\n\n".join(blocks)
    return joined or None


def _extract_error(response: dict[str, Any]) -> str:
    error = response.get("error")
    if isinstance(error, dict):
        message = error.get("message") or error.get("code")
        if message:
            return str(message)
    if isinstance(error, str) and error.strip():
        return error
    return "HarnessRouter response failed"


def _response_updates(task: dict[str, Any], response: dict[str, Any]) -> dict[str, Any]:
    status = str(response.get("status") or "").lower()
    now = utcnow()
    if status == "completed":
        return {
            "state": STATE_COMPLETED,
            "result_text": _extract_output_text(response),
            "error": None,
            "updated_at": now,
        }
    if status in {"failed", "incomplete"}:
        return {
            "state": STATE_FAILED,
            "error": _extract_error(response),
            "updated_at": now,
        }
    if status in {"cancelled", "canceled"}:
        return {
            "state": STATE_CANCELED,
            "error": "Canceled",
            "updated_at": now,
        }
    if task.get("state") == STATE_WORKING:
        return {}
    return {"state": STATE_WORKING, "updated_at": now}


def _timestamp(task: dict[str, Any]) -> str:
    value = task.get("updated_at")
    if isinstance(value, datetime):
        return _protojson_timestamp(ensure_utc(value))
    if isinstance(value, str):
        parsed = _parse_datetime(value)
        if parsed is not None:
            return _protojson_timestamp(ensure_utc(parsed))
    return ""


def _parse_datetime(text: str) -> datetime | None:
    raw = text.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


def _protojson_timestamp(value: datetime) -> str:
    # Mongo returns naive UTC datetimes; ProtoJSON Timestamp rejects a zone-less string.
    utc_value = value.astimezone(UTC)
    text = utc_value.strftime("%Y-%m-%dT%H:%M:%S")
    if utc_value.microsecond:
        text += f".{utc_value.microsecond:06d}"
    return text + "Z"


def _vanished_task(task_id: str) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "context_id": None,
        "state": STATE_FAILED,
        "error": "Task record not found",
        "updated_at": utcnow(),
    }


def _task_view(task: dict[str, Any]) -> dict[str, Any]:
    state = str(task.get("state") or STATE_SUBMITTED)
    task_id = str(task.get("task_id") or "")
    status: dict[str, Any] = {
        "state": _PROTO_STATE_BY_INTERNAL_STATE.get(state, "TASK_STATE_UNSPECIFIED")
    }
    timestamp = _timestamp(task)
    if timestamp:
        status["timestamp"] = timestamp
    error = task.get("error")
    if error and state in {STATE_FAILED, STATE_CANCELED}:
        status["message"] = {
            "messageId": f"{task_id}-m1",
            "role": "ROLE_AGENT",
            "parts": [{"text": str(error), "mediaType": "text/plain"}],
        }
    view: dict[str, Any] = {"id": task_id, "status": status}
    context_id = task.get("context_id")
    if context_id is not None:
        view["contextId"] = context_id
    result = task.get("result_text")
    if result is not None:
        view["artifacts"] = [
            {
                "artifactId": f"{task_id}-a1",
                "name": "response",
                "parts": [{"text": str(result), "mediaType": "text/plain"}],
            }
        ]
    return view
