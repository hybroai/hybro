"""The time limit of a Step's Agent call: the smaller of the Step's and the
owner's. The call's own task ends at it, and the agent is told after the write."""

from __future__ import annotations

import asyncio
import logging

import pytest

from session.service import time_limit
from tests._step_rig import (
    CommitHold,
    HeldAgent,
    blocking_stub,
    streaming_stub,
)

EXCEEDED = ("failed", "time_limit_exceeded")
CANCELED = ("failed", "canceled:client_canceled")
MESSAGE = "The Step ran over its time limit."


def _reads(step: dict) -> tuple[str, str | None]:
    return step["state"], step["reason"]


def _dropped(caplog) -> list[tuple[str, str]]:
    return [
        (r.change, r.why)
        for r in caplog.records
        if r.getMessage() == "step_write_dropped"
    ]


async def _held_rig(make_rig, **kwargs):
    agent = HeldAgent()
    rig = await make_rig(stub=agent.stub, transport=agent.transport, **kwargs)
    return rig, agent


@pytest.mark.parametrize(
    ("step", "owner", "limit"),
    [(None, 600.0, 600.0), (30, 600.0, 30), (900, 600.0, 600.0), (1, 0.5, 0.5)],
)
def test_the_smaller_limit_applies(step, owner, limit):
    assert time_limit(step, owner) == limit


async def test_a_stream_over_the_limit_fails_and_tells_the_agent_once(make_rig, caplog):
    caplog.set_level(logging.INFO)
    rig, agent = await _held_rig(make_rig, time_limit=0.2)
    # The limit's end commit is the third, after the send's and the task id's.
    end = CommitHold(rig.mongo, at="start", skip=2)
    async with rig.client() as client:
        session_id = (await rig.send(client)).json()["session_id"]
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
    (call,) = await rig.mongo.collection("core_agent_calls").find({})
    assert (call["state"], call["mode"], call["task_id"]) == (
        "failed",
        "stream",
        "task-1",
    )
    (ended_line,) = [r for r in caplog.records if r.getMessage() == "step_call_ended"]
    assert (ended_line.state, ended_line.code) == EXCEEDED


async def test_a_blocking_send_over_the_limit_fails(make_rig):
    rig = await make_rig(stub=blocking_stub(gate=asyncio.Event()), time_limit=0.2)
    async with rig.client() as client:
        session_id = (await rig.send(client)).json()["session_id"]
        step = await rig.ended(client, session_id, "req-1")
        assert _reads(step) == EXCEEDED
        assert step["error"]["code"] == "time_limit_exceeded"
        await rig.settle()
        assert len(await rig.frames(session_id)) == 2
    assert rig.stub.send_count == 1
    assert rig.stub.canceled_task_ids == []


async def test_a_larger_step_limit_is_cut_to_the_owners(make_rig):
    rig, _agent = await _held_rig(make_rig, time_limit=0.05)
    async with rig.client() as client:
        receipt = await rig.send(client, time_limit_seconds=3600)
        step = await rig.ended(client, receipt.json()["session_id"], "req-1")
        assert _reads(step) == EXCEEDED
        await rig.settle()


async def test_a_smaller_step_limit_applies(make_rig):
    rig, _agent = await _held_rig(make_rig)
    async with rig.client() as client:
        receipt = await rig.send(client, time_limit_seconds=1)
        step = await rig.ended(client, receipt.json()["session_id"], "req-1")
        assert _reads(step) == EXCEEDED
        await rig.settle()


async def test_a_limit_during_the_cards_retry_wait_sends_nothing(make_rig):
    async def held_sleep(_seconds: float) -> None:
        await asyncio.Event().wait()

    rig = await make_rig(
        stub=streaming_stub(card_failures=[503]), sleep=held_sleep, time_limit=0.05
    )
    async with rig.client() as client:
        session_id = (await rig.send(client)).json()["session_id"]
        step = await rig.ended(client, session_id, "req-1")
        assert _reads(step) == EXCEEDED
        await rig.settle()
    assert rig.stub.requests == []


async def test_a_result_before_the_limit_stays(make_rig):
    """The limit passes while the result is being stored, and changes nothing."""
    rig, agent = await _held_rig(make_rig, time_limit=0.3)
    agent.release.set()
    end = CommitHold(rig.mongo, at="start", skip=2)
    async with rig.client() as client:
        session_id = (await rig.send(client)).json()["session_id"]
        await end.wait()
        await asyncio.sleep(0.35)
        end.release.set()
        await rig.settle()
        step = await rig.step(client, session_id, "req-1")
        assert _reads(step) == ("completed", None)
        assert step["reply"] == "done"
        assert len(await rig.frames(session_id)) == 2
    assert agent.log == ["stream_closed"]


async def _cancel(client, session_id: str) -> dict:
    response = await client.post(f"/sessions/{session_id}/steps/req-1/cancel")
    assert response.status_code == 200, response.text
    return response.json()


async def test_a_cancel_that_commits_before_the_limit_wins(make_rig, caplog):
    rig, agent = await _held_rig(make_rig, time_limit=0.2)
    end = CommitHold(rig.mongo, at="start", skip=2)
    async with rig.client() as client:
        session_id = (await rig.send(client)).json()["session_id"]
        await end.wait()
        step = await _cancel(client, session_id)
        assert _reads(step) == CANCELED
        end.release.set()
        await rig.settle()
        assert await rig.step(client, session_id, "req-1") == step
        assert len(await rig.frames(session_id)) == 2
    assert _dropped(caplog) == [("end", "lost")]
    assert agent.log == ["stream_closed", "CancelTask task-1"]


async def test_a_limit_that_commits_before_the_cancel_wins(make_rig, caplog):
    rig, agent = await _held_rig(make_rig, time_limit=0.2)
    end = CommitHold(rig.mongo, at="start", skip=2)
    async with rig.client() as client:
        session_id = (await rig.send(client)).json()["session_id"]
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


async def test_a_shutdown_before_the_limit_writes_nothing(make_rig):
    rig, agent = await _held_rig(make_rig, time_limit=0.3)
    async with rig.client() as client:
        session_id = (await rig.send(client)).json()["session_id"]
        async with asyncio.timeout(5):
            while not agent.held:
                await asyncio.sleep(0.001)
        await rig.step_path.execution.stop()
        await asyncio.sleep(0.35)
        step = await rig.step(client, session_id, "req-1")
        assert step["state"] == "working"
    assert agent.log == ["stream_closed"]
