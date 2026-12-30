"""When a Step's Agent call ends at the latest: at its client's limit, else at the
owner's ceiling; before that at the owner's request limit, while the agent has named
no task. The call's own task ends at it, and the agent is told after the write."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress

import httpx
import pytest

from execution import call as execution_call
from execution import service as execution_service
from tests._step_rig import (
    CommitHold,
    HeldAgent,
    blocking_stub,
    streaming_stub,
    until,
)
from tests.fakes.a2a_v1_agent import completed_task_payload, text_status_update

WORKING = ("working", None)
COMPLETED = ("completed", None)
EXCEEDED = ("failed", "time_limit_exceeded")
CANCELED = ("failed", "canceled:client_canceled")
MESSAGE = "The Step ran over its time limit."
# The smallest limit a client can set.
LIMIT = {"time_limit_seconds": 1}
# Long enough that in a test only ``step_clock.move`` passes it.
MINUTE = {"time_limit_seconds": 60}


def _reads(step: dict) -> tuple[str, str | None]:
    return step["state"], step["reason"]


def _dropped(caplog) -> list[tuple[str, str]]:
    return [
        (r.change, r.why)
        for r in caplog.records
        if r.getMessage() == "step_write_dropped"
    ]


def _ended_lines(caplog) -> list[tuple[str, str | None]]:
    return [
        (r.state, r.code) for r in caplog.records if r.getMessage() == "step_call_ended"
    ]


def _followed_lines(caplog) -> list[tuple[str | None, str | None]]:
    return [
        (r.code, r.error_class)
        for r in caplog.records
        if r.getMessage() == "step_call_followed"
    ]


async def _held_rig(make_rig, *, sends_task: bool = True, **kwargs):
    agent = HeldAgent(sends_task=sends_task)
    rig = await make_rig(stub=agent.stub, transport=agent.transport, **kwargs)
    return rig, agent


async def _sent(rig, client, **body) -> str:
    response = await rig.send(client, **body)
    assert response.status_code == 200, response.text
    return response.json()["session_id"]


# -- the client's limit ----------------------------------------------------------


async def test_a_stream_over_the_limit_fails_and_tells_the_agent_once(
    make_rig, step_clock, caplog
):
    caplog.set_level(logging.INFO)
    rig, agent = await _held_rig(make_rig)
    # The limit's end commit is the third, after the send's and the task id's.
    end = CommitHold(rig.mongo, at="start", skip=2)
    async with rig.client() as client:
        session_id = await _sent(rig, client, **MINUTE)
        await until(lambda: agent.held == 1)
        step_clock.move(60)
        await end.wait()
        # The stream is closed, and the agent is told only after the write.
        assert agent.log == ["stream_closed"]
        end.release.set()
        await rig.settle()
        step = await rig.step(client, session_id, "req-1")
        assert _reads(step) == EXCEEDED
        assert step["error"] == {
            "code": "time_limit_exceeded",
            "message": MESSAGE,
            "agent_code": None,
            "agent_message": None,
        }
        working, ended = await rig.frames(session_id)
        assert working["state"] == "working"
        assert _reads(ended) == EXCEEDED and ended["error"] == step["error"]
    assert agent.log == ["stream_closed", "CancelTask task-1"]
    assert agent.stub.reads == []
    (call,) = await rig.mongo.collection("core_agent_calls").find({})
    assert (call["state"], call["mode"], call["task_id"]) == (
        "failed",
        "stream",
        "task-1",
    )
    (ended_line,) = [r for r in caplog.records if r.getMessage() == "step_call_ended"]
    assert (ended_line.state, ended_line.code) == EXCEEDED


async def test_the_limit_of_a_request_that_names_no_task(make_rig):
    rig = await make_rig(stub=blocking_stub(gate=asyncio.Event()))
    async with rig.client() as client:
        session_id = await _sent(rig, client, **LIMIT)
        assert _reads(await rig.ended(client, session_id, "req-1")) == EXCEEDED
        await rig.settle()
    assert rig.stub.canceled_task_ids == []


async def test_a_result_before_the_limit_stays(make_rig, step_clock):
    """The limit passes while the result is being stored, and changes nothing."""
    rig, agent = await _held_rig(make_rig)
    agent.release.set()
    end = CommitHold(rig.mongo, at="start", skip=2)
    async with rig.client() as client:
        session_id = await _sent(rig, client, **MINUTE)
        await end.wait()
        step_clock.move(60)
        # The due timers run while the commit is still held.
        await asyncio.sleep(0.001)
        end.release.set()
        await rig.settle()
        step = await rig.step(client, session_id, "req-1")
        assert _reads(step) == COMPLETED
        assert step["reply"] == "done"
        assert len(await rig.frames(session_id)) == 2
    assert agent.log == ["stream_closed"]


# -- the owner's request limit -----------------------------------------------------


@pytest.mark.parametrize("mode", ["stream", "send"])
async def test_a_request_that_names_no_task_ends_at_the_owners_limit(make_rig, mode):
    if mode == "stream":
        rig, _agent = await _held_rig(make_rig, sends_task=False, request_limit=0.2)
    else:
        rig = await make_rig(
            stub=blocking_stub(gate=asyncio.Event()), request_limit=0.2
        )
    async with rig.client() as client:
        session_id = await _sent(rig, client)
        step = await rig.ended(client, session_id, "req-1")
        assert _reads(step) == EXCEEDED
        assert step["error"]["code"] == "time_limit_exceeded"
        await rig.settle()
        assert len(await rig.frames(session_id)) == 2
    assert rig.stub.send_count == 1
    assert rig.stub.canceled_task_ids == []


@pytest.mark.parametrize("limit", [{}, {"time_limit_seconds": 3600}])
async def test_a_stream_that_named_its_task_runs_past_the_owners_limit(make_rig, limit):
    rig, agent = await _held_rig(make_rig, request_limit=0.1)
    async with rig.client() as client:
        session_id = await _sent(rig, client, **limit)
        await until(lambda: agent.held == 1)
        await asyncio.sleep(0.3)
        assert _reads(await rig.step(client, session_id, "req-1")) == WORKING
        agent.release.set()
        await rig.settle()
        assert _reads(await rig.step(client, session_id, "req-1")) == COMPLETED
    assert agent.log == ["stream_closed"]


async def test_a_task_id_that_is_stored_late_counts_from_its_frame(make_rig):
    rig, agent = await _held_rig(make_rig, request_limit=0.1)
    named = CommitHold(rig.mongo, at="start", skip=1)
    async with rig.client() as client:
        session_id = await _sent(rig, client)
        await named.wait()
        await asyncio.sleep(0.3)
        named.release.set()
        agent.release.set()
        await rig.settle()
        assert _reads(await rig.step(client, session_id, "req-1")) == COMPLETED
    assert agent.log == ["stream_closed"]


async def test_a_limit_during_the_cards_retry_wait_sends_nothing(make_rig):
    async def held_sleep(_seconds: float) -> None:
        await asyncio.Event().wait()

    rig = await make_rig(
        stub=streaming_stub(card_failures=[503]), sleep=held_sleep, request_limit=0.05
    )
    async with rig.client() as client:
        session_id = await _sent(rig, client)
        step = await rig.ended(client, session_id, "req-1")
        assert _reads(step) == EXCEEDED
        await rig.settle()
    assert rig.stub.requests == []


# -- the owner's ceiling -----------------------------------------------------------


@pytest.mark.parametrize("limit", [{}, {"time_limit_seconds": 3600}])
async def test_a_stream_at_the_ceiling_ends(make_rig, step_clock, limit):
    """It is not followed: a read could only show the task at work."""
    rig, agent = await _held_rig(make_rig, wait_ceiling_hours=0.5)
    async with rig.client() as client:
        session_id = await _sent(rig, client, **limit)
        await until(lambda: agent.held == 1)
        step_clock.move(1800)
        await rig.settle()
        step = await rig.step(client, session_id, "req-1")
        assert _reads(step) == ("failed", "agent_task_unfinished")
    assert agent.log == ["stream_closed", "CancelTask task-1"]
    assert agent.stub.reads == []


# -- the races ---------------------------------------------------------------------


async def _cancel(client, session_id: str) -> dict:
    response = await client.post(f"/sessions/{session_id}/steps/req-1/cancel")
    assert response.status_code == 200, response.text
    return response.json()


async def test_a_cancel_that_commits_before_the_limit_wins(
    make_rig, step_clock, caplog
):
    rig, agent = await _held_rig(make_rig)
    end = CommitHold(rig.mongo, at="start", skip=2)
    async with rig.client() as client:
        session_id = await _sent(rig, client, **MINUTE)
        await until(lambda: agent.held == 1)
        step_clock.move(60)
        await end.wait()
        step = await _cancel(client, session_id)
        assert _reads(step) == CANCELED
        end.release.set()
        await rig.settle()
        assert await rig.step(client, session_id, "req-1") == step
        assert len(await rig.frames(session_id)) == 2
    assert _dropped(caplog) == [("end", "lost")]
    assert agent.log == ["stream_closed", "CancelTask task-1"]


async def test_a_limit_that_commits_before_the_cancel_wins(
    make_rig, step_clock, caplog
):
    rig, agent = await _held_rig(make_rig)
    end = CommitHold(rig.mongo, at="start", skip=2)
    async with rig.client() as client:
        session_id = await _sent(rig, client, **MINUTE)
        await until(lambda: agent.held == 1)
        step_clock.move(60)
        await end.wait()
        # The cancel has read a running Step, and its commit has not started.
        cancel = CommitHold(rig.mongo, at="start")
        canceling = asyncio.create_task(_cancel(client, session_id))
        await cancel.wait()
        end.release.set()
        await rig.settle()
        cancel.release.set()
        step = await canceling
        assert _reads(step) == EXCEEDED
        await rig.settle()
        assert await rig.step(client, session_id, "req-1") == step
        assert len(await rig.frames(session_id)) == 2
    assert _dropped(caplog) == [("cancel", "lost")]
    assert agent.log == ["stream_closed", "CancelTask task-1"]


async def test_a_shutdown_before_the_limit_writes_nothing(make_rig, step_clock):
    rig, agent = await _held_rig(make_rig)
    async with rig.client() as client:
        session_id = await _sent(rig, client, **MINUTE)
        await until(lambda: agent.held == 1)
        await rig.step_path.execution.stop()
        step_clock.move(60)
        # Time for a write that must not come.
        await asyncio.sleep(0.05)
        step = await rig.step(client, session_id, "req-1")
        assert step["state"] == "working"
    assert agent.log == ["stream_closed"]


class _AnswersAtTheLimit(httpx.AsyncBaseTransport):
    """An agent's transport that answers the first message when the limit fires: the
    message is held until the limit cancels the call, and that cancellation goes no
    further. anyio loses one in this way when it comes as a connection opens, and the
    A2A library's server when it runs inside the call's task, as in
    ``test_step_real_agent``."""

    def __init__(self, agent, held: asyncio.Event) -> None:
        self._inner = agent.transport()
        self._stub = getattr(agent, "stub", agent)
        self._held = held

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and self._stub.send_count == 0:
            self._held.set()
            with suppress(asyncio.CancelledError):
                await asyncio.Event().wait()
        return await self._inner.handle_async_request(request)


async def _answers_at_the_limit(make_rig, agent, *, request_limit: float = 60):
    """The rig, and an event that is set while the message is held."""
    held = asyncio.Event()

    async def nap(_seconds: float) -> None:
        # The loop closes a stream that was left, some rounds later.
        await until(lambda: "stream_closed" in agent.log)

    rig = await make_rig(
        stub=getattr(agent, "stub", agent),
        transport=lambda: _AnswersAtTheLimit(agent, held),
        request_limit=request_limit,
        sleep=nap,
    )
    return rig, held


@pytest.mark.parametrize("make_stub", [streaming_stub, blocking_stub])
@pytest.mark.parametrize("limit", [{}, MINUTE], ids=["owner", "client"])
async def test_an_answer_that_is_there_when_the_limit_fires_counts(
    make_rig, step_clock, caplog, make_stub, limit
):
    caplog.set_level(logging.INFO)
    # The client's limit is the one that fires when there is one.
    rig, held = await _answers_at_the_limit(
        make_rig, make_stub(), request_limit=300 if limit else 60
    )
    async with rig.client() as client:
        session_id = await _sent(rig, client, **limit)
        await until(held.is_set)
        step_clock.move(60)
        await rig.settle()
        step = await rig.step(client, session_id, "req-1")
        assert (_reads(step), step["reply"]) == (COMPLETED, "done")
    assert _ended_lines(caplog) == [("done", None)]
    assert rig.stub.canceled_task_ids == []


@pytest.mark.parametrize("limit", [{}, MINUTE], ids=["owner", "client"])
async def test_a_task_that_is_named_when_the_limit_fires_is_followed(
    make_rig, step_clock, caplog, limit
):
    """The stream has no limit any more, so Hybro leaves it, open as it is, and reads
    the task."""
    caplog.set_level(logging.INFO)
    agent = HeldAgent()
    agent.stub.task_payload = completed_task_payload()
    rig, held = await _answers_at_the_limit(
        make_rig, agent, request_limit=300 if limit else 60
    )
    async with rig.client() as client:
        session_id = await _sent(rig, client, **limit)
        await until(held.is_set)
        step_clock.move(60)
        await rig.settle()
        step = await rig.step(client, session_id, "req-1")
        assert (_reads(step), step["reply"]) == (COMPLETED, "done")
    assert agent.log == ["stream_closed"]
    assert len(agent.stub.reads) == 1
    assert _followed_lines(caplog) == [("agent_task_unfinished", None)]
    assert _ended_lines(caplog) == [("done", None)]


@pytest.mark.parametrize(
    ("limit", "ended"),
    [({}, ("failed", "agent_task_unfinished")), (MINUTE, EXCEEDED)],
    ids=["owner", "client"],
)
async def test_a_task_that_is_named_when_the_limit_fires_and_cannot_be_read(
    make_rig, step_clock, caplog, limit, ended
):
    caplog.set_level(logging.INFO)
    agent = HeldAgent()
    agent.stub.task_answers["task-1"] = [
        {"error": {"code": -32601, "message": "no such method"}}
    ]
    rig, held = await _answers_at_the_limit(
        make_rig, agent, request_limit=300 if limit else 60
    )
    async with rig.client() as client:
        session_id = await _sent(rig, client, **limit)
        await until(held.is_set)
        step_clock.move(60)
        await rig.settle()
        assert _reads(await rig.step(client, session_id, "req-1")) == ended
    assert agent.log == ["stream_closed", "CancelTask task-1"]
    assert _followed_lines(caplog) == [("agent_task_unfinished", None)]
    (line,) = [r for r in caplog.records if r.getMessage() == "step_call_ended"]
    assert (line.state, line.code) == ended
    assert not hasattr(line, "error_stack")


@pytest.mark.parametrize("stop", ["cancel", "shutdown"])
async def test_a_stop_after_an_answer_at_the_limit(
    make_rig, step_clock, monkeypatch, caplog, stop
):
    """The files of the reply are being fetched."""
    caplog.set_level(logging.INFO)
    fetching = asyncio.Event()

    async def held_fetch(_files) -> list:
        fetching.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(execution_call, "read_files", held_fetch)
    rig, held = await _answers_at_the_limit(make_rig, blocking_stub())
    async with rig.client() as client:
        session_id = await _sent(rig, client)
        await until(held.is_set)
        step_clock.move(60)
        await asyncio.wait_for(fetching.wait(), 5)
        if stop == "cancel":
            assert _reads(await _cancel(client, session_id)) == CANCELED
            await rig.settle()
            assert _ended_lines(caplog) == [("canceled", None)]
            assert rig.stub.canceled_task_ids == ["task-1"]
        else:
            await rig.step_path.execution.stop()
            assert _reads(await rig.step(client, session_id, "req-1")) == WORKING
            assert _ended_lines(caplog) == []
            assert rig.stub.canceled_task_ids == []


# -- a bug in the call -------------------------------------------------------------


@pytest.mark.parametrize("part", ["run_call", "follow"])
async def test_an_error_no_one_expects_ends_the_step(
    make_rig, monkeypatch, caplog, part
):
    caplog.set_level(logging.INFO)

    async def broken(*_args, **_kwargs):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(execution_service, part, broken)
    # The stream ends with its task at work, so the task is followed.
    rig = await make_rig(
        stub=streaming_stub(
            frames=[{"statusUpdate": text_status_update()}],
            task_payload=completed_task_payload(),
        )
    )
    async with rig.client() as client:
        session_id = await _sent(rig, client)
        await rig.settle()
        step = await rig.step(client, session_id, "req-1")
        assert _reads(step) == ("failed", "agent_call_error")
        assert "secret detail" not in str(step)
    (line,) = [r for r in caplog.records if r.getMessage() == "step_call_ended"]
    assert (line.code, line.error_class) == ("agent_call_error", "RuntimeError")
    # Where the bug is, without its message.
    assert "broken" in str(line.error_stack)
    assert "secret detail" not in str(vars(line))
    # The agent of a task that may go on is told.
    assert rig.stub.canceled_task_ids == (["task-1"] if part == "follow" else [])
