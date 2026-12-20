"""Cancel one Step: the first commit wins, and the agent is told after it."""

from __future__ import annotations

import asyncio
import logging

import httpx
import pytest
from pymongo.errors import DuplicateKeyError, PyMongoError

from a2a_adapter import client_facade
from events import Lost
from tests._step_rig import (
    CommitHold,
    HeldAgent,
    blocking_stub,
    streaming_stub,
    until,
)

CANCELED = ("failed", "canceled:client_canceled")


async def _cancel(client, session_id: str, step_id: str) -> httpx.Response:
    return await client.post(f"/sessions/{session_id}/steps/{step_id}/cancel")


def _reads(step: dict) -> tuple[str, str | None]:
    return step["state"], step["reason"]


def _dropped(caplog) -> list[tuple[str, str]]:
    return [
        (r.change, r.why)
        for r in caplog.records
        if r.getMessage() == "step_write_dropped"
    ]


def _call_states(caplog) -> list[str]:
    return [r.state for r in caplog.records if r.getMessage() == "step_call_ended"]


async def _held_rig(make_rig, **kwargs):
    agent = HeldAgent(**kwargs)
    rig = await make_rig(stub=agent.stub, transport=agent.transport)
    return rig, agent


async def _working(rig, agent: HeldAgent, client, step_id: str = "req-1", **body):
    """Send a Step and wait until its stream is held open; the Session's id."""
    held = agent.held
    receipt = await rig.send(client, step_id, **body)
    assert receipt.status_code == 200, receipt.text
    await until(lambda: agent.held == held + 1)
    return receipt.json()["session_id"]


async def test_a_cancel_ends_a_working_step_and_tells_the_agent_once(make_rig, caplog):
    caplog.set_level(logging.INFO)
    rig, agent = await _held_rig(make_rig)
    async with rig.client() as client:
        session_id = await _working(rig, agent, client)
        response = await _cancel(client, session_id, "req-1")
        assert response.status_code == 200, response.text
        step = response.json()
        assert _reads(step) == CANCELED
        assert step["error"] is None
        assert step["reply"] is None and step["replied_at"] is None
        await rig.settle()
        assert await rig.step(client, session_id, "req-1") == step
        working, ended = await rig.frames(session_id)
        assert working["state"] == "working"
        assert _reads(ended) == CANCELED
        assert ended["error"] is None and ended["reply"] is None
        # The Session reads by its latest Step.
        session = (await client.get(f"/sessions/{session_id}")).json()
        assert _reads(session) == CANCELED
        assert session["history"][0]["error"] is None
    assert agent.log == ["stream_closed", "CancelTask task-1"]
    (stored,) = await rig.mongo.collection("core_steps").find({})
    assert stored["state"] == "canceled"
    assert stored["error"]["code"] == "client_canceled"
    assert stored["error"]["message"] == "The client canceled the Step."
    (call,) = await rig.mongo.collection("core_agent_calls").find({})
    assert call["state"] == "canceled"
    assert call["error"]["code"] == "client_canceled"
    assert call["ended_at"] is not None
    assert _call_states(caplog) == ["canceled"]
    assert _dropped(caplog) == []


# -- the race with the result: the first commit wins -------------------------


async def test_a_cancel_that_commits_before_the_result_wins(make_rig, caplog):
    caplog.set_level(logging.INFO)
    rig, agent = await _held_rig(make_rig)
    async with rig.client() as client:
        session_id = await _working(rig, agent, client)
        # The answer has arrived, and its commit has not started.
        end = CommitHold(rig.mongo, at="start")
        agent.release.set()
        await end.wait()
        step = (await _cancel(client, session_id, "req-1")).json()
        end.release.set()
        await rig.settle()
        assert _reads(step) == CANCELED
        assert await rig.step(client, session_id, "req-1") == step
        assert [_reads(f) for f in await rig.frames(session_id)] == [
            ("working", None),
            CANCELED,
        ]
    assert _dropped(caplog) == [("end", "lost")]
    assert agent.log == ["stream_closed"]
    (stored,) = await rig.mongo.collection("core_steps").find({})
    assert stored["result"] is None


async def test_a_result_that_commits_before_the_cancel_wins(make_rig, caplog):
    caplog.set_level(logging.INFO)
    rig, agent = await _held_rig(make_rig)
    async with rig.client() as client:
        session_id = await _working(rig, agent, client)
        # The cancel has read a running Step, and its commit has not started.
        cancel = CommitHold(rig.mongo, at="start")
        canceling = asyncio.create_task(_cancel(client, session_id, "req-1"))
        await cancel.wait()
        agent.release.set()
        await rig.settle()
        cancel.release.set()
        response = await canceling
        assert response.status_code == 200, response.text
        step = response.json()
        assert _reads(step) == ("completed", None)
        assert step["reply"] == "done"
        assert await rig.step(client, session_id, "req-1") == step
        assert [_reads(f) for f in await rig.frames(session_id)] == [
            ("working", None),
            ("completed", None),
        ]
    assert _dropped(caplog) == [("cancel", "lost")]
    assert agent.log == ["stream_closed"]


# -- telling the agent ---------------------------------------------------------


async def test_a_blocking_step_is_canceled_without_a_tasks_cancel(make_rig, caplog):
    caplog.set_level(logging.INFO)
    rig = await make_rig(stub=blocking_stub(gate=asyncio.Event()))
    async with rig.client() as client:
        session_id = (await rig.send(client)).json()["session_id"]
        await until(lambda: rig.stub.send_count == 1)
        step = (await _cancel(client, session_id, "req-1")).json()
        assert _reads(step) == CANCELED
        await rig.settle()
        assert await rig.step(client, session_id, "req-1") == step
        assert len(await rig.frames(session_id)) == 2
    assert rig.stub.canceled_task_ids == []
    assert _a2a_calls(caplog, "message_send") == ["cancelled"]


async def test_a_stream_without_a_task_id_is_only_closed(make_rig):
    rig, agent = await _held_rig(make_rig, sends_task=False)
    async with rig.client() as client:
        session_id = await _working(rig, agent, client)
        step = (await _cancel(client, session_id, "req-1")).json()
        assert _reads(step) == CANCELED
        await rig.settle()
        assert await rig.step(client, session_id, "req-1") == step
    assert agent.log == ["stream_closed"]


def _a2a_calls(caplog, operation: str) -> list[str]:
    return [
        r.outcome
        for r in caplog.records
        if r.getMessage() == "a2a_call_completed" and r.operation == operation
    ]


@pytest.mark.parametrize("refusal", ["error_answer", "no_answer"])
async def test_an_agent_that_does_not_cancel_changes_nothing(make_rig, caplog, refusal):
    caplog.set_level(logging.INFO)
    rig, agent = await _held_rig(make_rig)
    agent.cancel_gate.clear()
    if refusal == "error_answer":
        agent.stub.cancel_error = {"code": -32002, "message": "cannot cancel"}
    else:
        agent.cancel_failure = httpx.ReadTimeout("no answer")
    async with rig.client() as client:
        session_id = await _working(rig, agent, client)
        # The route answers while the agent still holds its ``tasks/cancel``.
        step = (await _cancel(client, session_id, "req-1")).json()
        assert _reads(step) == CANCELED
        assert _a2a_calls(caplog, "task_cancel") == []
        agent.cancel_gate.set()
        await rig.settle()
        assert await rig.step(client, session_id, "req-1") == step
        assert len(await rig.frames(session_id)) == 2
    assert agent.log == ["stream_closed", "CancelTask task-1"]
    assert _a2a_calls(caplog, "task_cancel") == ["error"]


async def test_cancel_remote_task_ends_at_its_one_limit(monkeypatch):
    """httpx limits each wait; an agent that trickles its answer passes them."""
    from a2a_adapter import bounded_http
    from tests._step_rig import AGENT_URL, card

    class _Trickle(httpx.AsyncByteStream):
        async def __aiter__(self):
            while True:
                yield b" "
                await asyncio.sleep(0.01)

    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            return httpx.Response(
                200, headers={"content-type": "application/json"}, stream=_Trickle()
            )

    monkeypatch.setattr(bounded_http, "_network_transport", lambda: _Transport())
    acknowledged = await asyncio.wait_for(
        client_facade.cancel_remote_task(
            card(), "task-1", registered_url=AGENT_URL, timeout=0.1
        ),
        5,
    )
    assert acknowledged is False


# -- before the send reaches the agent -------------------------------------------


async def test_a_cancel_before_the_call_starts_reaches_no_agent(make_rig, caplog):
    rig = await make_rig()
    async with rig.client() as client:
        session_id = await rig.open(client)
        # The send has committed, and its route has not started the call.
        send = CommitHold(rig.mongo, at="committed")
        sending = asyncio.create_task(rig.send(client, "a", session_id=session_id))
        await send.wait()
        step = (await _cancel(client, session_id, "a")).json()
        assert _reads(step) == CANCELED
        send.release.set()
        assert (await sending).status_code == 200
        await rig.settle()
        assert await rig.step(client, session_id, "a") == step
        assert len(await rig.frames(session_id)) == 2
    assert rig.stub.card_requests == [] and rig.stub.requests == []
    (not_started,) = [
        r for r in caplog.records if r.getMessage() == "step_call_not_started"
    ]
    assert not_started.reason == "stopped"


async def test_a_cancel_during_the_card_fetch_sends_nothing(make_rig):
    stub = streaming_stub()
    fetching = asyncio.Event()

    class _HeldCard(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            assert request.method == "GET", "a send reached the agent"
            fetching.set()
            await asyncio.Event().wait()

    rig = await make_rig(stub=stub, transport=lambda: _HeldCard())
    async with rig.client() as client:
        session_id = (await rig.send(client)).json()["session_id"]
        await asyncio.wait_for(fetching.wait(), 5)
        step = (await _cancel(client, session_id, "req-1")).json()
        assert _reads(step) == CANCELED
        await rig.settle()
        assert await rig.step(client, session_id, "req-1") == step


async def test_a_cancel_during_the_cards_retry_wait_sends_nothing(make_rig):
    waiting = asyncio.Event()

    async def held_sleep(_seconds: float) -> None:
        waiting.set()
        await asyncio.Event().wait()

    rig = await make_rig(stub=streaming_stub(card_failures=[503]), sleep=held_sleep)
    async with rig.client() as client:
        session_id = (await rig.send(client)).json()["session_id"]
        await asyncio.wait_for(waiting.wait(), 5)
        step = (await _cancel(client, session_id, "req-1")).json()
        assert _reads(step) == CANCELED
        await rig.settle()
        assert await rig.step(client, session_id, "req-1") == step
    assert rig.stub.requests == []


# -- repeated and concurrent cancels ---------------------------------------------


async def test_a_cancel_of_an_ended_step_returns_it_as_it_reads(make_rig):
    rig, agent = await _held_rig(make_rig)
    async with rig.client() as client:
        session_id = await _working(rig, agent, client, "a")
        canceled = (await _cancel(client, session_id, "a")).json()
        agent.release.set()
        await rig.send(client, "b", session_id=session_id)
        await rig.send(client, "c", session_id=session_id, skill_id="missing")
        await rig.settle()
        steps = {s: await rig.step(client, session_id, s) for s in ("a", "b", "c")}
        assert steps["a"] == canceled
        assert steps["b"]["state"] == "completed"
        assert _reads(steps["c"]) == ("failed", "skill_not_found")
        frames = await rig.frames(session_id)
        requests = list(agent.log)
        for step_id, step in steps.items():
            response = await _cancel(client, session_id, step_id)
            assert response.status_code == 200
            assert response.json() == step
        await rig.settle()
        assert await rig.frames(session_id) == frames
        assert agent.log == requests


async def test_two_concurrent_cancels_end_the_step_once(make_rig, caplog):
    rig, agent = await _held_rig(make_rig)
    async with rig.client() as client:
        session_id = await _working(rig, agent, client)
        first = CommitHold(rig.mongo, at="start")
        canceling = asyncio.create_task(_cancel(client, session_id, "req-1"))
        await first.wait()
        step = (await _cancel(client, session_id, "req-1")).json()
        first.release.set()
        assert (await canceling).json() == step
        assert _reads(step) == CANCELED
        await rig.settle()
        assert len(await rig.frames(session_id)) == 2
    assert agent.log == ["stream_closed", "CancelTask task-1"]
    assert _dropped(caplog) == [("cancel", "lost")]


async def test_the_sessions_other_steps_keep_running(make_rig):
    rig, agent = await _held_rig(make_rig)
    async with rig.client() as client:
        session_id = await _working(rig, agent, client, "a")
        await _working(rig, agent, client, "b", session_id=session_id)
        assert _reads((await _cancel(client, session_id, "b")).json()) == CANCELED
        session = (await client.get(f"/sessions/{session_id}")).json()
        assert session["state"] == "working"
        agent.release.set()
        await rig.settle()
        assert (await rig.step(client, session_id, "a"))["state"] == "completed"
        # ``b`` is the latest Step.
        session = (await client.get(f"/sessions/{session_id}")).json()
        assert _reads(session) == CANCELED
        assert len(await rig.frames(session_id)) == 4
    assert [line for line in agent.log if line.startswith("CancelTask")] == [
        "CancelTask task-2"
    ]


# -- who and which ---------------------------------------------------------------


async def test_another_clients_session_and_an_unknown_step_are_404(make_rig):
    rig, agent = await _held_rig(make_rig)
    robot = await rig.clients.create("Robot")
    async with rig.client() as client, rig.client(token=robot.token) as other:
        session_id = await _working(rig, agent, client)
        foreign = await _cancel(other, session_id, "req-1")
        unknown = await _cancel(client, session_id, "nope")
        no_session = await _cancel(client, "nope", "req-1")
        assert (await rig.step(client, session_id, "req-1"))["state"] == "working"
        agent.release.set()
        await rig.settle()
    assert [r.status_code for r in (foreign, unknown, no_session)] == [404] * 3
    assert foreign.json()["detail"]["code"] == "session_not_found"
    assert unknown.json()["detail"] == {
        "code": "step_not_found",
        "message": "Step not found",
        "session_id": session_id,
        "step_id": "nope",
    }
    assert no_session.json()["detail"]["code"] == "session_not_found"


async def test_a_step_id_with_a_slash_is_canceled(make_rig):
    rig, agent = await _held_rig(make_rig)
    async with rig.client() as client:
        session_id = await _working(rig, agent, client, "turn/1/step")
        step = (await _cancel(client, session_id, "turn/1/step")).json()
        assert step["step_id"] == "turn/1/step"
        assert _reads(step) == CANCELED


# -- a failed store ----------------------------------------------------------------


async def test_a_failed_cancel_commit_is_503_and_a_retry_cancels(make_rig, caplog):
    rig, agent = await _held_rig(make_rig)
    async with rig.client() as client:
        session_id = await _working(rig, agent, client)
        rig.mongo.fail_commit = RuntimeError("store down at mongo.internal")
        response = await _cancel(client, session_id, "req-1")
        assert response.status_code == 503, response.text
        assert response.json()["detail"]["code"] == "step_store_unavailable"
        assert "mongo.internal" not in response.text + caplog.text
        assert _dropped(caplog) == [("cancel", "failed")]
        # The call goes on.
        assert (await rig.step(client, session_id, "req-1"))["state"] == "working"
        assert agent.log == []
        assert _reads((await _cancel(client, session_id, "req-1")).json()) == CANCELED
        await rig.settle()
    assert agent.log == ["stream_closed", "CancelTask task-1"]


async def test_a_step_left_working_by_a_failed_end_is_canceled(make_rig):
    rig, agent = await _held_rig(make_rig)
    async with rig.client() as client:
        session_id = await _working(rig, agent, client)
        rig.mongo.fail_commit = RuntimeError("store down")
        agent.release.set()
        await rig.settle()
        assert (await rig.step(client, session_id, "req-1"))["state"] == "working"
        step = (await _cancel(client, session_id, "req-1")).json()
        assert _reads(step) == CANCELED
        assert await rig.step(client, session_id, "req-1") == step
        assert len(await rig.frames(session_id)) == 2
    assert agent.log == ["stream_closed"]


async def test_no_call_stays_in_memory_after_it_ended_or_was_not_sent(make_rig):
    rig = await make_rig()
    calls = rig.step_path.execution._running
    async with rig.client() as client:
        session_id = (await rig.send(client, "done")).json()["session_id"]
        await rig.settle()
        assert not calls

        rig.mongo.fail_commit = RuntimeError("store down")
        failed = await rig.send(client, "failed", session_id=session_id)
        assert failed.status_code == 503
        assert not calls


async def test_a_call_whose_event_fails_does_not_stay_in_memory(make_rig, monkeypatch):
    rig = await make_rig()

    async def fails(*args, **kwargs):
        raise PyMongoError("store down")

    monkeypatch.setattr(rig.step_path.sessions, "_call_event", fails)
    async with rig.client() as client:
        assert (await rig.send(client, "a")).status_code == 503
    assert not rig.step_path.execution._running
    assert rig.stub.card_requests == []


@pytest.mark.parametrize(
    ("write", "error", "status"),
    [("steps", DuplicateKeyError("taken"), 503), ("sessions", Lost(), 409)],
)
async def test_a_send_that_loses_on_its_rerun_leaves_no_call(
    make_rig, monkeypatch, write, error, status
):
    """The first attempt made the call, its commit conflicted, and the rerun
    found the request id taken or the Session closed."""
    rig = await make_rig()
    async with rig.client() as client:
        session_id = await rig.open(client)
        sessions = rig.step_path.sessions
        repository, name = {
            "steps": (sessions._steps, "create"),
            "sessions": (sessions._sessions, "touch"),
        }[write]
        original = getattr(repository, name)
        attempts = 0

        async def second_fails(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 2:
                raise error
            return await original(*args, **kwargs)

        monkeypatch.setattr(repository, name, second_fails)
        rig.mongo.fail_next_commits = 1
        response = await rig.send(client, "a", session_id=session_id)
        assert response.status_code == status, response.text
        assert attempts == 2
        assert not rig.step_path.execution._running
    assert rig.stub.card_requests == []


async def test_waiting_for_the_calls_ends_when_they_are_all_done(make_rig):
    """A task that is done but whose callback has not run yet is still kept."""
    rig = await make_rig()
    execution = rig.step_path.execution
    task = asyncio.create_task(asyncio.sleep(0))
    await asyncio.wait({task})
    execution._tasks.add(task)
    asyncio.get_running_loop().call_soon(execution._tasks.discard, task)
    await execution.wait_idle()
    assert not execution._tasks


async def test_a_shutdown_tells_no_agent(make_rig):
    rig, agent = await _held_rig(make_rig)
    async with rig.client() as client:
        session_id = await _working(rig, agent, client)
        await rig.step_path.execution.stop()
        assert (await rig.step(client, session_id, "req-1"))["state"] == "working"
    assert agent.log == ["stream_closed"]
