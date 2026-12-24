from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime
from typing import Any

import pytest
from a2a.types import SendMessageResponse, Task, TaskState
from google.protobuf import json_format

from a2a_bridge.harnessrouter_client import HarnessRouterError
from a2a_bridge.protocols import A2ABridgeForbiddenError
from a2a_bridge.repository import A2ABridgeRepository
from a2a_bridge.service import (
    AGENT_NOT_FOUND,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    TASK_NOT_CANCELABLE,
    TASK_NOT_FOUND,
    BridgeService,
)
from tests.fakes.a2a_bridge import (
    FakeAgentRepository,
    FakeHarnessRouterClient,
    FakeMongoDAL,
)

AGENT_ID = "agent-1"
OTHER_AGENT_ID = "agent-2"
HARNESS_ID = "harness-1"


def _agent_doc(agent_id: str = AGENT_ID, **overrides: Any) -> dict[str, Any]:
    doc = {
        "agent_id": agent_id,
        "agent_status": "active",
        "bridge": {"kind": "harness", "harness_id": HARNESS_ID},
        "agent_card": {"name": "Kimi — Dev", "url": "http://bridge/agent-1"},
    }
    doc.update(overrides)
    return doc


def _envelope(method: str, params: dict | None = None, request_id: Any = 1) -> dict:
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        body["params"] = params
    return body


def _message_params(text: str = "hello", context_id: str | None = None) -> dict:
    message: dict[str, Any] = {
        "messageId": "m-1",
        "role": "ROLE_USER",
        "parts": [{"text": text, "mediaType": "text/plain"}],
    }
    if context_id is not None:
        message["contextId"] = context_id
    return {"message": message}


def _non_blocking(params: dict[str, Any]) -> dict[str, Any]:
    return {**params, "configuration": {"returnImmediately": True}}


def _service(
    *,
    agents: FakeAgentRepository | None = None,
    client: FakeHarnessRouterClient | None = None,
    blocking_timeout: float = 30.0,
    poll_interval: float = 0.01,
    require_loopback: bool = False,
) -> tuple[BridgeService, FakeAgentRepository, FakeHarnessRouterClient]:
    agent_repository = agents or FakeAgentRepository()
    harness_client = client or FakeHarnessRouterClient()
    service = BridgeService(
        A2ABridgeRepository(FakeMongoDAL()),
        agent_repository,
        harness_client,
        require_loopback=require_loopback,
        blocking_timeout_seconds=blocking_timeout,
        poll_interval_seconds=poll_interval,
    )
    return service, agent_repository, harness_client


def _seed_task(
    service: BridgeService,
    task_id: str,
    *,
    state: str = "working",
    response_id: str | None = "resp-1",
    agent_id: str = AGENT_ID,
    context_id: str = "ctx-1",
) -> None:
    service._repository._tasks.documents.append(
        {
            "task_id": task_id,
            "seq": 1,
            "context_id": context_id,
            "agent_id": agent_id,
            "harness_id": HARNESS_ID,
            "message_text": "hi",
            "state": state,
            "c1_response_id": response_id,
            "cancel_requested": False,
            "attempts": 0,
            "not_before": None,
            "created_at": None,
            "updated_at": None,
        }
    )


async def test_get_card_returns_card_only_for_active_bridge_agents() -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    agents.agents["inactive"] = _agent_doc("inactive", agent_status="inactive")
    agents.agents["plain"] = _agent_doc("plain", bridge=None)
    agents.agents["no-harness"] = _agent_doc(
        "no-harness", bridge={"kind": "harness", "harness_id": ""}
    )
    service, _, _ = _service(agents=agents)

    assert await service.get_card(AGENT_ID) == _agent_doc()["agent_card"]
    assert await service.get_card("inactive") is None
    assert await service.get_card("plain") is None
    assert await service.get_card("no-harness") is None
    assert await service.get_card("missing") is None


@pytest.mark.parametrize("client_host", [None, "203.0.113.9", "testclient"])
async def test_handle_jsonrpc_rejects_non_loopback_hosts(client_host) -> None:
    service, _, _ = _service(require_loopback=True)

    with pytest.raises(A2ABridgeForbiddenError):
        await service.handle_jsonrpc(
            AGENT_ID, _envelope("GetTask", {"id": "task-1"}), client_host=client_host
        )


@pytest.mark.parametrize("client_host", ["127.0.0.1", "::1"])
async def test_handle_jsonrpc_allows_loopback_hosts(client_host) -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    service, _, _ = _service(agents=agents, require_loopback=True)

    response = await service.handle_jsonrpc(
        AGENT_ID,
        _envelope("SendMessage", _non_blocking(_message_params())),
        client_host=client_host,
    )

    assert response["result"]["task"]["status"]["state"] == "TASK_STATE_SUBMITTED"


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({}, INVALID_REQUEST),
        ({"jsonrpc": "1.0", "id": 1, "method": "GetTask"}, INVALID_REQUEST),
        ({"jsonrpc": "2.0", "id": 1, "method": 5}, INVALID_REQUEST),
        (_envelope("GetTask", ["not", "a", "dict"]), INVALID_PARAMS),
        (_envelope("Bogus", ["not", "a", "dict"]), METHOD_NOT_FOUND),
        (_envelope("message/send", _message_params()), METHOD_NOT_FOUND),
        (_envelope("unknown/method", {}), METHOD_NOT_FOUND),
    ],
)
async def test_handle_jsonrpc_envelope_errors(body: dict, code: int) -> None:
    service, _, _ = _service()

    response = await service.handle_jsonrpc(AGENT_ID, body)

    assert response["error"]["code"] == code


async def test_message_send_rejects_unknown_agent() -> None:
    service, _, _ = _service()

    response = await service.handle_jsonrpc(
        "missing", _envelope("SendMessage", _non_blocking(_message_params()))
    )

    assert response["error"]["code"] == AGENT_NOT_FOUND


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"message": {"parts": [{"raw": "abc"}]}},
        {"message": {"parts": [{"text": "   ", "mediaType": "text/plain"}]}},
        {"message": "not-a-message"},
        {"message": {"parts": "text"}, "contextId": "ctx-1"},
    ],
)
async def test_message_send_rejects_invalid_params(params: dict) -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    service, _, _ = _service(agents=agents)

    response = await service.handle_jsonrpc(AGENT_ID, _envelope("SendMessage", params))

    assert response["error"]["code"] == INVALID_PARAMS


async def test_message_send_non_blocking_creates_context_and_task() -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    service, _, client = _service(agents=agents)

    response = await service.handle_jsonrpc(
        AGENT_ID,
        _envelope("SendMessage", _non_blocking(_message_params("hello", "ctx-1"))),
    )

    result = response["result"]["task"]
    assert response["id"] == 1
    assert "kind" not in result
    assert result["contextId"] == "ctx-1"
    assert result["status"]["state"] == "TASK_STATE_SUBMITTED"
    assert "artifacts" not in result
    assert re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,9})?Z",
        result["status"]["timestamp"],
    )
    parsed = json_format.ParseDict(response["result"], SendMessageResponse())
    assert parsed.task.id == result["id"]
    context = await service._repository.get_context("ctx-1")
    assert context["agent_id"] == AGENT_ID
    assert context["harness_id"] == HARNESS_ID
    assert context["next_seq"] == 1
    task = await service._repository.get_task(result["id"])
    assert task["message_text"] == "hello"
    assert client.created == []


async def test_message_send_generates_context_when_missing() -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    service, _, _ = _service(agents=agents)

    response = await service.handle_jsonrpc(
        AGENT_ID, _envelope("SendMessage", _non_blocking(_message_params()))
    )

    context_id = response["result"]["task"]["contextId"]
    assert isinstance(context_id, str) and len(context_id) == 32
    assert await service._repository.get_context(context_id) is not None


async def test_message_send_continues_context_from_task_id() -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    service, _, _ = _service(agents=agents)
    first = await service.handle_jsonrpc(
        AGENT_ID,
        _envelope("SendMessage", _non_blocking(_message_params("hi", "ctx-1"))),
    )
    first_id = first["result"]["task"]["id"]
    # A continuation revises a finished task; the first one is marked done here.
    await service._repository.update_task(
        first_id,
        {
            "state": "completed",
            "result_text": "done",
            "updated_at": datetime.now(UTC),
        },
    )
    follow_up = _message_params("again")["message"]
    follow_up["taskId"] = first_id

    response = await service.handle_jsonrpc(
        AGENT_ID, _envelope("SendMessage", _non_blocking({"message": follow_up}))
    )

    result = response["result"]["task"]
    # The continuation reopens the task it names, so the caller keeps polling
    # the same task id.
    assert result["id"] == first_id
    assert result["contextId"] == "ctx-1"
    context = await service._repository.get_context("ctx-1")
    assert context["next_seq"] == 2
    task = await service._repository.get_task(result["id"])
    assert task["message_text"] == "again"
    assert task["state"] == "submitted"
    assert task["result_text"] is None
    assert task["attempts"] == 0


async def test_message_send_rejects_unknown_or_foreign_task_id() -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    service, _, _ = _service(agents=agents)
    _seed_task(service, "task-foreign", agent_id=OTHER_AGENT_ID, context_id="ctx-9")

    async def send(task_id: str) -> dict:
        message = _message_params("again")["message"]
        message["taskId"] = task_id
        return await service.handle_jsonrpc(
            AGENT_ID, _envelope("SendMessage", _non_blocking({"message": message}))
        )

    assert (await send("task-404"))["error"]["code"] == TASK_NOT_FOUND
    assert (await send("task-foreign"))["error"]["code"] == TASK_NOT_FOUND
    assert await service._repository.get_context("ctx-9") is None


async def test_message_send_rejects_task_id_that_disagrees_with_context_id() -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    service, _, _ = _service(agents=agents)
    _seed_task(service, "task-1", context_id="ctx-1")
    message = _message_params("again", context_id="ctx-2")["message"]
    message["taskId"] = "task-1"

    response = await service.handle_jsonrpc(
        AGENT_ID, _envelope("SendMessage", _non_blocking({"message": message}))
    )

    assert response["error"]["code"] == INVALID_PARAMS
    assert response["error"]["message"] == "Task does not belong to the given context"


async def test_message_send_rejects_context_owned_by_another_agent() -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    service, _, _ = _service(agents=agents)
    await service._repository.create_context(
        "ctx-shared", agent_id=OTHER_AGENT_ID, harness_id=HARNESS_ID
    )

    response = await service.handle_jsonrpc(
        AGENT_ID,
        _envelope(
            "SendMessage", _non_blocking(_message_params(context_id="ctx-shared"))
        ),
    )

    assert response["error"]["code"] == INVALID_PARAMS
    assert response["error"]["message"] == "Context belongs to another agent"


async def test_message_send_blocking_waits_for_terminal_state() -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    service, _, _ = _service(agents=agents, blocking_timeout=2.0)

    async def finish() -> None:
        await asyncio.sleep(0.03)
        tasks = service._repository._tasks.documents
        tasks[0].update(
            {"state": "completed", "result_text": "done", "updated_at": None}
        )

    finisher = asyncio.create_task(finish())
    response = await service.handle_jsonrpc(
        AGENT_ID, _envelope("SendMessage", _message_params())
    )
    await finisher

    result = response["result"]["task"]
    assert result["status"]["state"] == "TASK_STATE_COMPLETED"
    assert result["artifacts"] == [
        {
            "artifactId": f"{result['id']}-a1",
            "name": "response",
            "parts": [{"text": "done", "mediaType": "text/plain"}],
        }
    ]


async def test_message_send_blocking_returns_submitted_on_timeout() -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    service, _, _ = _service(agents=agents, blocking_timeout=0.02)

    response = await service.handle_jsonrpc(
        AGENT_ID,
        _envelope(
            "SendMessage",
            {**_message_params(), "configuration": {"returnImmediately": False}},
        ),
    )

    assert response["result"]["task"]["status"]["state"] == "TASK_STATE_SUBMITTED"


async def test_message_send_blocking_emits_protojson_timestamp_for_naive_datetime() -> (
    None
):
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    service, _, _ = _service(agents=agents, blocking_timeout=2.0)

    async def finish() -> None:
        await asyncio.sleep(0.03)
        # pymongo returns naive UTC datetimes unless the client is tz_aware.
        service._repository._tasks.documents[0].update(
            {
                "state": "completed",
                "result_text": "done",
                "updated_at": datetime(2026, 12, 22, 16, 1, 48, 850123),
            }
        )

    finisher = asyncio.create_task(finish())
    response = await service.handle_jsonrpc(
        AGENT_ID, _envelope("SendMessage", _message_params())
    )
    await finisher

    task = response["result"]["task"]
    assert task["status"]["timestamp"] == "2026-12-22T16:01:48.850123Z"
    parsed = json_format.ParseDict(response["result"], SendMessageResponse())
    expected = datetime(2026, 12, 22, 16, 1, 48, 850123, tzinfo=UTC)
    assert parsed.task.status.timestamp.seconds == int(expected.timestamp())
    assert parsed.task.status.timestamp.nanos == 850123000


async def test_message_send_blocking_reports_failed_when_task_record_disappeares() -> (
    None
):
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    service, _, _ = _service(agents=agents, blocking_timeout=2.0)

    async def vanish() -> None:
        await asyncio.sleep(0.03)
        service._repository._tasks.documents.clear()

    vanisher = asyncio.create_task(vanish())
    response = await service.handle_jsonrpc(
        AGENT_ID, _envelope("SendMessage", _message_params("hi", "ctx-1"))
    )
    await vanisher

    result = response["result"]["task"]
    assert result["status"]["state"] == "TASK_STATE_FAILED"
    assert result["status"]["message"]["parts"] == [
        {"text": "Task record not found", "mediaType": "text/plain"}
    ]
    assert "contextId" not in result
    parsed = json_format.ParseDict(response["result"], SendMessageResponse())
    assert parsed.task.status.state == TaskState.TASK_STATE_FAILED


@pytest.mark.parametrize(
    "stored",
    ["2026-12-22T16:01:48Z", "2026-12-22T16:01:48+00:00", "2026-12-22 16:01:48"],
)
async def test_tasks_get_normalizes_string_timestamps(stored: str) -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    service, _, _ = _service(agents=agents)
    _seed_task(service, "task-1", state="completed", response_id=None)
    service._repository._tasks.documents[0]["updated_at"] = stored

    response = await service.handle_jsonrpc(
        AGENT_ID, _envelope("GetTask", {"id": "task-1"})
    )

    assert response["result"]["status"]["timestamp"] == "2026-12-22T16:01:48Z"
    parsed = json_format.ParseDict(response["result"], Task())
    expected = datetime(2026, 12, 22, 16, 1, 48, tzinfo=UTC)
    assert parsed.status.timestamp.seconds == int(expected.timestamp())


async def test_tasks_get_omits_timestamp_it_cannot_parse() -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    service, _, _ = _service(agents=agents)
    _seed_task(service, "task-1", state="completed", response_id=None)
    service._repository._tasks.documents[0]["updated_at"] = "yesterday"

    response = await service.handle_jsonrpc(
        AGENT_ID, _envelope("GetTask", {"id": "task-1"})
    )

    assert "timestamp" not in response["result"]["status"]
    assert json_format.ParseDict(response["result"], Task()).status.state == (
        TaskState.TASK_STATE_COMPLETED
    )


async def test_tasks_get_errors() -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    service, _, _ = _service(agents=agents)
    _seed_task(service, "task-1", agent_id=OTHER_AGENT_ID)

    missing_id = await service.handle_jsonrpc(AGENT_ID, _envelope("GetTask", {}))
    foreign = await service.handle_jsonrpc(
        AGENT_ID, _envelope("GetTask", {"id": "task-1"})
    )
    unknown = await service.handle_jsonrpc(
        AGENT_ID, _envelope("GetTask", {"id": "nope"})
    )

    assert missing_id["error"]["code"] == INVALID_PARAMS
    assert foreign["error"]["code"] == TASK_NOT_FOUND
    assert unknown["error"]["code"] == TASK_NOT_FOUND


async def test_tasks_get_refreshes_completed_response_into_artifact() -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    client = FakeHarnessRouterClient()
    client.responses["resp-1"] = {
        "id": "resp-1",
        "status": "completed",
        "output": [
            {"content": [{"type": "output_text", "text": "hello "}]},
            {"content": [{"type": "output_text", "text": "world"}]},
        ],
    }
    service, _, _ = _service(agents=agents, client=client)
    _seed_task(service, "task-1")

    response = await service.handle_jsonrpc(
        AGENT_ID, _envelope("GetTask", {"id": "task-1"})
    )

    assert response["result"]["status"]["state"] == "TASK_STATE_COMPLETED"
    assert response["result"]["artifacts"] == [
        {
            "artifactId": "task-1-a1",
            "name": "response",
            "parts": [{"text": "hello \n\nworld", "mediaType": "text/plain"}],
        }
    ]
    parsed = json_format.ParseDict(response["result"], Task())
    assert parsed.status.state == TaskState.TASK_STATE_COMPLETED


async def test_tasks_get_surfaces_failed_response_message() -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    client = FakeHarnessRouterClient()
    client.responses["resp-1"] = {
        "id": "resp-1",
        "status": "failed",
        "error": {"message": "boom"},
    }
    service, _, _ = _service(agents=agents, client=client)
    _seed_task(service, "task-1")

    response = await service.handle_jsonrpc(
        AGENT_ID, _envelope("GetTask", {"id": "task-1"})
    )

    status = response["result"]["status"]
    assert status["state"] == "TASK_STATE_FAILED"
    assert status["message"]["messageId"] == "task-1-m1"
    assert status["message"]["role"] == "ROLE_AGENT"
    assert status["message"]["parts"] == [{"text": "boom", "mediaType": "text/plain"}]
    parsed = json_format.ParseDict(response["result"], Task())
    assert parsed.status.message.parts[0].text == "boom"


async def test_refresh_task_marks_missing_response_failed() -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    client = FakeHarnessRouterClient()
    client.get_response = _raising(HarnessRouterError("gone", status_code=404))
    service, _, _ = _service(agents=agents, client=client)
    _seed_task(service, "task-1")

    task = await service.refresh_task(await service._repository.get_task("task-1"))

    assert task["state"] == "failed"
    assert task["error"] == "HarnessRouter response not found"


async def test_refresh_task_keeps_task_on_transient_error() -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    client = FakeHarnessRouterClient()
    client.get_response = _raising(HarnessRouterError("blip", status_code=503))
    service, _, _ = _service(agents=agents, client=client)
    _seed_task(service, "task-1")

    task = await service.refresh_task(await service._repository.get_task("task-1"))

    assert task["state"] == "working"


async def test_tasks_cancel_queued_task_without_calling_harnessrouter() -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    service, _, client = _service(agents=agents)
    _seed_task(service, "task-1", state="submitted", response_id=None)

    response = await service.handle_jsonrpc(
        AGENT_ID, _envelope("CancelTask", {"id": "task-1"})
    )

    assert response["result"]["status"]["state"] == "TASK_STATE_CANCELED"
    assert client.canceled == []
    task = await service._repository.get_task("task-1")
    assert task["cancel_requested"] is True


async def test_tasks_cancel_in_flight_task_cancels_harnessrouter_response() -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    service, _, client = _service(agents=agents)
    _seed_task(service, "task-1")

    response = await service.handle_jsonrpc(
        AGENT_ID, _envelope("CancelTask", {"id": "task-1"})
    )

    assert client.canceled == ["resp-1"]
    assert response["result"]["status"]["state"] == "TASK_STATE_CANCELED"


async def test_tasks_cancel_keeps_task_when_cancel_call_fails() -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    client = FakeHarnessRouterClient()
    client.cancel_response = _raising(HarnessRouterError("nope", status_code=500))
    client.responses["resp-1"] = {"id": "resp-1", "status": "in_progress"}
    service, _, _ = _service(agents=agents, client=client)
    _seed_task(service, "task-1")

    response = await service.handle_jsonrpc(
        AGENT_ID, _envelope("CancelTask", {"id": "task-1"})
    )

    assert response["result"]["status"]["state"] == "TASK_STATE_WORKING"
    task = await service._repository.get_task("task-1")
    # The failed cancel is rolled back so the task can still finish normally.
    assert task["cancel_requested"] is False


async def test_tasks_cancel_terminal_task_is_not_cancelable() -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    service, _, client = _service(agents=agents)
    _seed_task(service, "task-1", state="completed")

    response = await service.handle_jsonrpc(
        AGENT_ID, _envelope("CancelTask", {"id": "task-1"})
    )

    assert response["error"]["code"] == TASK_NOT_CANCELABLE
    assert response["error"]["message"] == (
        "Task is in a terminal state and cannot be canceled"
    )
    assert client.canceled == []


async def test_tasks_cancel_unknown_task() -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    service, _, _ = _service(agents=agents)

    response = await service.handle_jsonrpc(
        AGENT_ID, _envelope("CancelTask", {"id": "nope"})
    )

    assert response["error"]["code"] == TASK_NOT_FOUND


def _raising(exc: Exception):
    async def raise_it(*args: Any, **kwargs: Any) -> dict:
        raise exc

    return raise_it


async def test_get_card_enforces_loopback_client_host() -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    service, _, _ = _service(agents=agents, require_loopback=True)

    with pytest.raises(A2ABridgeForbiddenError):
        await service.get_card(AGENT_ID, client_host="203.0.113.5")
    assert await service.get_card(AGENT_ID, client_host="127.0.0.1") is not None
    assert await service.get_card(AGENT_ID, client_host="::1") is not None


async def test_message_send_rejects_continuing_a_task_still_in_progress() -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    service, _, _ = _service(agents=agents)
    _seed_task(service, "task-1", state="working", response_id="resp-1")
    message = _message_params("again", context_id="ctx-1")["message"]
    message["taskId"] = "task-1"

    response = await service.handle_jsonrpc(
        AGENT_ID, _envelope("SendMessage", _non_blocking({"message": message}))
    )

    assert response["error"]["code"] == INVALID_PARAMS
    assert response["error"]["message"] == "Task is still in progress"


async def test_tasks_get_projects_non_text_output_into_artifact_parts() -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    client = FakeHarnessRouterClient()
    client.responses["resp-1"] = {
        "id": "resp-1",
        "status": "completed",
        "output": [
            {
                "content": [
                    {
                        "type": "output_image",
                        "url": "https://files.example/shot.png",
                        "media_type": "image/png",
                    }
                ]
            }
        ],
    }
    service, _, _ = _service(agents=agents, client=client)
    _seed_task(service, "task-1")

    response = await service.handle_jsonrpc(
        AGENT_ID, _envelope("GetTask", {"id": "task-1"})
    )

    assert response["result"]["status"]["state"] == "TASK_STATE_COMPLETED"
    assert response["result"]["artifacts"] == [
        {
            "artifactId": "task-1-a1",
            "name": "response",
            "parts": [
                {"url": "https://files.example/shot.png", "mediaType": "image/png"}
            ],
        }
    ]
    json_format.ParseDict(response["result"], Task())
