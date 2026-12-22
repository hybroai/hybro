from __future__ import annotations

import asyncio
from typing import Any

import pytest

from a2a_bridge.harnessrouter_client import HarnessRouterError
from a2a_bridge.protocols import A2ABridgeForbiddenError
from a2a_bridge.repository import A2ABridgeRepository
from a2a_bridge.service import (
    AGENT_NOT_FOUND,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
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
        "kind": "message",
        "messageId": "m-1",
        "role": "user",
        "parts": [{"kind": "text", "text": text}],
    }
    if context_id is not None:
        message["contextId"] = context_id
    return {"message": message}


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
            AGENT_ID, _envelope("tasks/get", {"id": "task-1"}), client_host=client_host
        )


@pytest.mark.parametrize("client_host", ["127.0.0.1", "::1"])
async def test_handle_jsonrpc_allows_loopback_hosts(client_host) -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    service, _, _ = _service(agents=agents, require_loopback=True)

    response = await service.handle_jsonrpc(
        AGENT_ID,
        _envelope("message/send", _message_params()),
        client_host=client_host,
    )

    assert response["result"]["status"]["state"] == "submitted"


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({}, INVALID_REQUEST),
        ({"jsonrpc": "1.0", "id": 1, "method": "tasks/get"}, INVALID_REQUEST),
        ({"jsonrpc": "2.0", "id": 1, "method": 5}, INVALID_REQUEST),
        (_envelope("tasks/get", ["not", "a", "dict"]), INVALID_PARAMS),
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
        "missing", _envelope("message/send", _message_params())
    )

    assert response["error"]["code"] == AGENT_NOT_FOUND


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"message": {"parts": [{"kind": "file", "data": "abc"}]}},
        {"message": {"parts": [{"kind": "text", "text": "   "}]}},
        {"message": "not-a-message"},
        {"message": {"parts": "text"}, "contextId": "ctx-1"},
    ],
)
async def test_message_send_rejects_invalid_params(params: dict) -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    service, _, _ = _service(agents=agents)

    response = await service.handle_jsonrpc(AGENT_ID, _envelope("message/send", params))

    assert response["error"]["code"] == INVALID_PARAMS


async def test_message_send_non_blocking_creates_context_and_task() -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    service, _, client = _service(agents=agents)

    response = await service.handle_jsonrpc(
        AGENT_ID,
        _envelope("message/send", _message_params("hello", context_id="ctx-1")),
    )

    result = response["result"]
    assert response["id"] == 1
    assert result["kind"] == "task"
    assert result["contextId"] == "ctx-1"
    assert result["status"]["state"] == "submitted"
    assert "artifacts" not in result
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
        AGENT_ID, _envelope("message/send", _message_params())
    )

    context_id = response["result"]["contextId"]
    assert isinstance(context_id, str) and len(context_id) == 32
    assert await service._repository.get_context(context_id) is not None


async def test_message_send_rejects_context_owned_by_another_agent() -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    service, _, _ = _service(agents=agents)
    await service._repository.create_context(
        "ctx-shared", agent_id=OTHER_AGENT_ID, harness_id=HARNESS_ID
    )

    response = await service.handle_jsonrpc(
        AGENT_ID,
        _envelope("message/send", _message_params(context_id="ctx-shared")),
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
        AGENT_ID,
        _envelope("message/send", {**_message_params(), "blocking": True}),
    )
    await finisher

    result = response["result"]
    assert result["status"]["state"] == "completed"
    assert result["artifacts"][0]["parts"][0]["text"] == "done"


async def test_message_send_blocking_returns_submitted_on_timeout() -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    service, _, _ = _service(agents=agents, blocking_timeout=0.02)

    response = await service.handle_jsonrpc(
        AGENT_ID,
        _envelope(
            "message/send",
            {**_message_params(), "configuration": {"blocking": True}},
        ),
    )

    assert response["result"]["status"]["state"] == "submitted"


async def test_tasks_get_errors() -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    service, _, _ = _service(agents=agents)
    _seed_task(service, "task-1", agent_id=OTHER_AGENT_ID)

    missing_id = await service.handle_jsonrpc(AGENT_ID, _envelope("tasks/get", {}))
    foreign = await service.handle_jsonrpc(
        AGENT_ID, _envelope("tasks/get", {"id": "task-1"})
    )
    unknown = await service.handle_jsonrpc(
        AGENT_ID, _envelope("tasks/get", {"id": "nope"})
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
        AGENT_ID, _envelope("tasks/get", {"id": "task-1"})
    )

    assert response["result"]["status"]["state"] == "completed"
    assert response["result"]["artifacts"] == [
        {
            "artifactId": "task-1-a1",
            "name": "response",
            "parts": [{"kind": "text", "text": "hello \n\nworld"}],
        }
    ]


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
        AGENT_ID, _envelope("tasks/get", {"id": "task-1"})
    )

    status = response["result"]["status"]
    assert status["state"] == "failed"
    assert status["message"]["parts"][0]["text"] == "boom"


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
        AGENT_ID, _envelope("tasks/cancel", {"id": "task-1"})
    )

    assert response["result"]["status"]["state"] == "canceled"
    assert client.canceled == []
    task = await service._repository.get_task("task-1")
    assert task["cancel_requested"] is True


async def test_tasks_cancel_in_flight_task_cancels_harnessrouter_response() -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    service, _, client = _service(agents=agents)
    _seed_task(service, "task-1")

    response = await service.handle_jsonrpc(
        AGENT_ID, _envelope("tasks/cancel", {"taskId": "task-1"})
    )

    assert client.canceled == ["resp-1"]
    assert response["result"]["status"]["state"] == "canceled"


async def test_tasks_cancel_keeps_task_when_cancel_call_fails() -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    client = FakeHarnessRouterClient()
    client.cancel_response = _raising(HarnessRouterError("nope", status_code=500))
    client.responses["resp-1"] = {"id": "resp-1", "status": "in_progress"}
    service, _, _ = _service(agents=agents, client=client)
    _seed_task(service, "task-1")

    response = await service.handle_jsonrpc(
        AGENT_ID, _envelope("tasks/cancel", {"id": "task-1"})
    )

    assert response["result"]["status"]["state"] == "working"
    task = await service._repository.get_task("task-1")
    assert task["cancel_requested"] is True


async def test_tasks_cancel_terminal_task_is_noop() -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    service, _, client = _service(agents=agents)
    _seed_task(service, "task-1", state="completed")

    response = await service.handle_jsonrpc(
        AGENT_ID, _envelope("tasks/cancel", {"id": "task-1"})
    )

    assert response["result"]["status"]["state"] == "completed"
    assert client.canceled == []


async def test_tasks_cancel_unknown_task() -> None:
    agents = FakeAgentRepository()
    agents.agents[AGENT_ID] = _agent_doc()
    service, _, _ = _service(agents=agents)

    response = await service.handle_jsonrpc(
        AGENT_ID, _envelope("tasks/cancel", {"id": "nope"})
    )

    assert response["error"]["code"] == TASK_NOT_FOUND


def _raising(exc: Exception):
    async def raise_it(*args: Any, **kwargs: Any) -> dict:
        raise exc

    return raise_it
