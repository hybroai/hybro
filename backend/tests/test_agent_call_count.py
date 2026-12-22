"""An agent's call count: one for each call that reached the agent and ended by itself."""

from __future__ import annotations

import httpx
import pytest

from a2a_adapter.address_policy import AddressRefusedError
from tests._step_rig import (
    AGENT_ID,
    CommitHold,
    HeldAgent,
    card,
    streaming_stub,
    until,
)
from tests.fakes.a2a_v1_agent import completed_task_payload, input_required_task_payload

DONE = (AGENT_ID, True)
FAILED = (AGENT_ID, False)


async def _run(rig) -> dict:
    async with rig.client() as client:
        response = await rig.send(client)
        assert response.status_code == 200, response.text
        step = await rig.ended(client, response.json()["session_id"], "req-1")
    await rig.settle()
    return step


async def test_a_done_call_counts_as_a_success(make_rig):
    rig = await make_rig()
    assert (await _run(rig))["state"] == "completed"
    assert rig.registry.counted == [DONE]


async def test_a_failed_call_counts_without_a_success(make_rig):
    task = completed_task_payload()
    task["status"]["state"] = "TASK_STATE_FAILED"
    rig = await make_rig(stub=streaming_stub(frames=[{"task": task}]))
    assert (await _run(rig))["reason"] == "agent_failed"
    assert rig.registry.counted == [FAILED]


async def test_a_call_with_a_question_counts_once_at_its_end(make_rig):
    ask = {"task": input_required_task_payload(question="Which city?")}
    rig = await make_rig(stub=streaming_stub(script=[[ask]]))
    async with rig.client() as client:
        session_id, question = await rig.asked(client)
        assert rig.registry.counted == []
        answered = await rig.reply(
            client, session_id, question["question_id"], text="Paris"
        )
        assert answered.status_code == 200, answered.text
        await rig.settle()
        assert (await rig.step(client, session_id, "req-1"))["state"] == "completed"
    assert rig.registry.counted == [DONE]


async def test_a_call_goes_on_after_a_restart_and_counts_once(make_rig):
    agent = HeldAgent()
    rig = await make_rig(stub=agent.stub, transport=agent.transport)
    agent.stub.task_payload = completed_task_payload(task_id="task-1")
    async with rig.client() as client:
        session_id = (await rig.send(client)).json()["session_id"]
        await until(lambda: agent.held == 1)
        await rig.set_call(session_id, task_id="task-1")
        await rig.restart()
        await rig.settle()
        assert (await rig.step(client, session_id, "req-1"))["state"] == "completed"
    assert rig.registry.counted == [DONE]


class _RefusedAtConnect(httpx.AsyncBaseTransport):
    """Serves the card and refuses the address when the message is sent."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self._inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            raise AddressRefusedError("refused")
        return await self._inner.handle_async_request(request)


@pytest.mark.parametrize(
    ("options", "body", "code"),
    [
        ({"card_bytes": b'{"name": 3}'}, {}, "agent_card_invalid"),
        ({}, {"skill_id": "none"}, "skill_not_found"),
        ({"card": card(url="http://127.0.0.1:9/a2a")}, {}, "agent_address_refused"),
    ],
)
async def test_a_call_that_was_never_sent_does_not_count(make_rig, options, body, code):
    rig = await make_rig(stub=streaming_stub(**options))
    async with rig.client() as client:
        session_id = (await rig.send(client, **body)).json()["session_id"]
        step = await rig.ended(client, session_id, "req-1")
        await rig.settle()
    assert (step["error"]["code"], rig.stub.send_count) == (code, 0)
    assert rig.registry.counted == []


async def test_an_address_refused_at_the_send_does_not_count(make_rig):
    stub = streaming_stub()
    rig = await make_rig(
        stub=stub, transport=lambda: _RefusedAtConnect(stub.transport())
    )
    step = await _run(rig)
    assert (step["error"]["code"], stub.send_count) == ("agent_address_refused", 0)
    assert rig.registry.counted == []


async def test_an_end_that_loses_to_a_cancel_does_not_count(make_rig):
    agent = HeldAgent()
    rig = await make_rig(stub=agent.stub, transport=agent.transport)
    async with rig.client() as client:
        session_id = (await rig.send(client)).json()["session_id"]
        await until(lambda: agent.held == 1)
        end = CommitHold(rig.mongo, at="start")
        agent.release.set()
        await end.wait()
        await client.post(f"/sessions/{session_id}/steps/req-1/cancel")
        end.release.set()
        await rig.settle()
        step = await rig.step(client, session_id, "req-1")
    assert step["reason"] == "canceled:client_canceled"
    assert rig.registry.counted == []


async def test_a_counter_that_fails_changes_nothing(make_rig, caplog, monkeypatch):
    monkeypatch.setattr("session.service.log_id", lambda value: f"log_id:{value}")
    rig = await make_rig()
    rig.registry.count_failure = RuntimeError("store down")
    assert (await _run(rig))["state"] == "completed"
    (line,) = [r for r in caplog.records if r.getMessage() == "agent_call_count_failed"]
    assert (line.agent_id, line.state) == (f"log_id:{AGENT_ID}", "done")
