"""The agent's task id is on the call record as soon as a stream names it."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from tests._core_mongo import MONGO_KINDS, core_mongo
from tests._step_rig import CommitHold, HeldAgent, StepRig, streaming_stub, until
from tests.fakes.a2a_v1_agent import (
    completed_task_payload,
    input_required_task_payload,
    text_artifact_update,
    text_status_update,
)

WORKING = {"statusUpdate": text_status_update()}
ARTIFACT = {"artifactUpdate": text_artifact_update(text="part")}
CANCELED = ("failed", "canceled:client_canceled")


@pytest.fixture(params=MONGO_KINDS)
async def mongo(request):
    async with core_mongo(request.param) as mongo:
        yield mongo


async def _held(make_rig, *, mongo: Any = None, **kwargs) -> tuple[StepRig, HeldAgent]:
    agent = HeldAgent(**kwargs)
    rig = await make_rig(stub=agent.stub, transport=agent.transport, mongo=mongo)
    return rig, agent


def _reads(step: dict) -> tuple[str, str | None]:
    return step["state"], step["reason"]


def _dropped(caplog) -> list[tuple[str, str]]:
    return [
        (r.change, r.why)
        for r in caplog.records
        if r.getMessage() == "step_write_dropped"
    ]


def _told(agent: HeldAgent) -> list[str]:
    return [line for line in agent.log if line.startswith("CancelTask")]


async def _rows(rig: StepRig, name: str) -> list[dict]:
    return list(await rig.mongo.collection(name).find({}))


async def _reached(rig: StepRig) -> tuple[str | None, str | None, str | None]:
    (call,) = await _rows(rig, "core_agent_calls")
    return call["task_id"], call["context_id"], call["mode"]


async def _silent_commits(rig: StepRig) -> int:
    """How many commits of the one Session had no Event."""
    (counter,) = await _rows(rig, "core_event_seq")
    return counter["writes"] - counter["seq"]


async def _log(rig: StepRig) -> list[tuple[str, str]]:
    events = await _rows(rig, "core_events")
    return [(e["record"], e["state"]) for e in sorted(events, key=lambda e: e["seq"])]


async def _send(rig: StepRig, client, **body: Any) -> str:
    response = await rig.send(client, **body)
    assert response.status_code == 200, response.text
    return response.json()["session_id"]


@pytest.mark.parametrize("opening", [WORKING, ARTIFACT], ids=["status", "artifact"])
async def test_the_first_frame_with_a_task_stores_it(make_rig, opening):
    rig, agent = await _held(make_rig, opening=[opening])
    async with rig.client() as client:
        session_id = await _send(rig, client)
        await until(lambda: agent.held == 1)
        assert await _reached(rig) == ("task-1", "ctx-1", "stream")
        assert await _log(rig) == [
            ("session", "open"),
            ("step", "running"),
            ("call", "running"),
        ]
        agent.release.set()
        await rig.settle()
        frames = await rig.frames(session_id)
        assert [f["state"] for f in frames] == ["working", "completed"]
        assert await _log(rig) == [
            ("session", "open"),
            ("step", "running"),
            ("call", "running"),
            ("call", "done"),
            ("step", "done"),
        ]


async def test_it_is_written_once_for_many_frames(make_rig):
    rig, agent = await _held(make_rig, opening=[WORKING, ARTIFACT, WORKING])
    async with rig.client() as client:
        await _send(rig, client)
        await until(lambda: agent.held == 1)
        assert await _silent_commits(rig) == 1
        agent.release.set()
        await rig.settle()
    assert await _silent_commits(rig) == 1


async def test_not_for_a_first_frame_that_ends_the_exchange(make_rig):
    rig = await make_rig(
        stub=streaming_stub(
            script=[
                [{"task": input_required_task_payload()}],
                [WORKING, {"task": completed_task_payload()}],
            ]
        )
    )
    async with rig.client() as client:
        session_id, question = await rig.asked(client)
        assert await _silent_commits(rig) == 0
        # Nor for the answer: the call has its task.
        await rig.reply(client, session_id, question["question_id"], text="Oslo")
        step = await rig.ended(client, session_id, "req-1")
        assert step["state"] == "completed"
        await rig.settle()
    assert await _silent_commits(rig) == 0


async def test_not_for_a_first_frame_that_ends_the_task(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        await _send(rig, client)
        await rig.settle()
    assert await _silent_commits(rig) == 0
    assert (await _reached(rig))[0] == "task-1"


async def test_a_frame_without_the_agents_task_id_stores_nothing(make_rig):
    """The parser fills a missing one with the message id."""
    bare = text_status_update()
    del bare["taskId"], bare["contextId"]
    rig, agent = await _held(make_rig, opening=[{"statusUpdate": bare}])
    async with rig.client() as client:
        await _send(rig, client)
        await until(lambda: agent.held == 1)
        assert await _reached(rig) == (None, None, None)
        assert await _silent_commits(rig) == 0
        agent.release.set()
        await rig.settle()


@pytest.mark.parametrize("stop", ["cancel", "close", "delete"])
async def test_a_stop_during_the_write(make_rig, mongo, caplog, stop):
    rig, agent = await _held(make_rig, mongo=mongo)
    async with rig.client() as client:
        hold = CommitHold(rig.mongo, at="start", skip=1)
        session_id = await _send(rig, client)
        await hold.wait()
        path = f"/sessions/{session_id}"
        if stop == "delete":
            response = await client.delete(path)
        elif stop == "close":
            response = await client.post(f"{path}/close")
        else:
            response = await client.post(f"{path}/steps/req-1/cancel")
        assert response.status_code == 200, response.text
        await rig.settle()
        if stop == "delete":
            assert await _rows(rig, "core_agent_calls") == []
        else:
            step = await rig.step(client, session_id, "req-1")
            assert _reads(step) == (CANCELED if stop == "cancel" else ("closed", None))
            assert (await _rows(rig, "core_agent_calls"))[0]["state"] == "canceled"
    assert _told(agent) == ["CancelTask task-1"]
    assert _dropped(caplog) == []
    assert agent.held == 0 and not rig.step_path.execution._running


async def test_a_cancel_inside_the_open_transaction(make_rig, mongo, caplog):
    """The write has reached the store, and its transaction rolls back."""
    rig, agent = await _held(make_rig, mongo=mongo)
    execution, written = rig.step_path.execution, asyncio.Event()
    keep_task = execution.keep_task

    async def held(*args) -> None:
        await keep_task(*args)
        written.set()
        await asyncio.Event().wait()

    execution.keep_task = held
    async with rig.client() as client:
        session_id = await _send(rig, client)
        await asyncio.wait_for(written.wait(), 5)
        path = f"/sessions/{session_id}/steps/req-1/cancel"
        # The open transaction holds the call's record, so the cancel's commit would
        # wait for it: the call is stopped first.
        execution.stop_call((await _rows(rig, "core_agent_calls"))[0]["call_id"])
        response = await client.post(path)
        assert response.status_code == 200, response.text
        await rig.settle()
        assert _reads(await rig.step(client, session_id, "req-1")) == CANCELED
    (call,) = await _rows(rig, "core_agent_calls")
    assert (call["state"], call["task_id"]) == ("canceled", None)
    assert _told(agent) == ["CancelTask task-1"]
    assert _dropped(caplog) == []


async def test_the_time_limit_during_the_write(make_rig, step_clock, caplog):
    agent = HeldAgent()
    rig = await make_rig(stub=agent.stub, transport=agent.transport)
    async with rig.client() as client:
        hold = CommitHold(rig.mongo, at="start", skip=1)
        session_id = await _send(rig, client, time_limit_seconds=60)
        await hold.wait()
        step_clock.move(60)
        await rig.settle()
        step = await rig.step(client, session_id, "req-1")
        assert _reads(step) == ("failed", "time_limit_exceeded")
    assert await _reached(rig) == ("task-1", "ctx-1", "stream")
    assert _told(agent) == ["CancelTask task-1"]
    assert _dropped(caplog) == []


async def test_a_shutdown_during_the_write(make_rig, caplog):
    rig, agent = await _held(make_rig)
    async with rig.client() as client:
        hold = CommitHold(rig.mongo, at="start", skip=1)
        session_id = await _send(rig, client)
        await hold.wait()
        await rig.step_path.execution.stop()
        assert (await rig.step(client, session_id, "req-1"))["state"] == "working"
    (call,) = await _rows(rig, "core_agent_calls")
    assert (call["state"], call["task_id"]) == ("running", None)
    assert _told(agent) == []
    assert _dropped(caplog) == []


async def test_a_record_that_ended_first_is_not_tried_again(make_rig, caplog):
    rig, agent = await _held(make_rig, opening=[WORKING, WORKING, WORKING])
    async with rig.client() as client:
        hold = CommitHold(rig.mongo, at="start", skip=1)
        session_id = await _send(rig, client)
        await hold.wait()

        async def end(change) -> None:
            await change.collection("core_agent_calls").find_one_and_update(
                {"session_id": session_id}, {"$set": {"state": "failed"}}
            )

        await rig.step_path.events.commit(session_id, end)
        hold.release.set()
        await until(lambda: agent.held == 1)
        assert _dropped(caplog) == [("task_id", "lost")]
        assert await _reached(rig) == (None, None, None)
        agent.release.set()
        await rig.settle()


async def test_a_write_that_failed_is_tried_at_the_next_frame(make_rig, caplog):
    rig, agent = await _held(make_rig, opening=[WORKING, WORKING, WORKING])
    async with rig.client() as client:
        hold = CommitHold(rig.mongo, at="start", skip=1)
        session_id = await _send(rig, client)
        await hold.wait()
        rig.mongo.fail_commit = RuntimeError("store down at mongo.internal")
        hold.release.set()
        await until(lambda: agent.held == 1)
        assert _dropped(caplog) == [("task_id", "failed")]
        assert not any("mongo.internal" in repr(vars(r)) for r in caplog.records)
        assert await _reached(rig) == ("task-1", "ctx-1", "stream")
        assert await _silent_commits(rig) == 1
        agent.release.set()
        step = await rig.ended(client, session_id, "req-1")
        assert (step["state"], step["reply"]) == ("completed", "done")


async def test_a_write_that_always_fails_ends_no_step(make_rig, caplog):
    """The end commit stores the id, as before."""
    rig, agent = await _held(make_rig)
    async with rig.client() as client:
        hold = CommitHold(rig.mongo, at="start", skip=1)
        session_id = await _send(rig, client)
        await hold.wait()
        rig.mongo.fail_commit = RuntimeError("store down")
        hold.release.set()
        await until(lambda: agent.held == 1)
        assert (await _reached(rig))[0] is None
        agent.release.set()
        step = await rig.ended(client, session_id, "req-1")
        assert step["state"] == "completed"
    assert (await _reached(rig))[0] == "task-1"
    assert _dropped(caplog) == [("task_id", "failed")]
