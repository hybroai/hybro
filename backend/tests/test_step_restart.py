"""Hybro stops in the middle of an Agent call and starts again: the start pass
follows a call whose task it knows, and fails the others ``interrupted``."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from tests._core_mongo import MONGO_KINDS, core_mongo
from tests._step_rig import (
    CommitHold,
    HeldAgent,
    HeldSleep,
    StepRig,
    blocking_stub,
    open_stream,
    streaming_stub,
    until,
)
from tests.fakes.a2a_v1_agent import (
    completed_task_payload,
    input_required_task_payload,
    text_status_update,
)

WORKING = ("working", None)
WAITING = ("waiting_on_client", None)
COMPLETED = ("completed", None)
CANCELED = ("failed", "canceled:client_canceled")
INTERRUPTED = ("failed", "interrupted")
EXCEEDED = ("failed", "time_limit_exceeded")
AT_WORK = {
    "id": "task-1",
    "contextId": "ctx-1",
    "status": {"state": "TASK_STATE_WORKING"},
}
UNKNOWN = {"error": {"code": -32001, "message": "no such task"}}
REFUSED = httpx.ConnectError("refused")
REPORT = completed_task_payload(text="the report")


@pytest.fixture(params=MONGO_KINDS)
async def mongo(request):
    async with core_mongo(request.param) as mongo:
        yield mongo


@pytest.fixture
async def make_held(mongo, make_rig):
    """A rig over ``mongo`` whose agent holds its stream open, and what its task
    then reads."""

    async def make(*reads: Any, asks: int = 0, **options: Any):
        agent = HeldAgent(asks=asks)
        agent.stub.task_answers["task-1"] = list(reads)
        rig = await make_rig(
            mongo=mongo, stub=agent.stub, transport=agent.transport, **options
        )
        return rig, agent

    return make


def _reads(step: dict) -> tuple[str, str | None]:
    return step["state"], step["reason"]


def _question(message_id: str = "status-msg") -> dict[str, Any]:
    return input_required_task_payload(message_id=message_id)


def _lines(caplog, event: str) -> list[Any]:
    return [r for r in caplog.records if r.getMessage() == event]


async def _call(rig: StepRig, step_id: str = "req-1") -> dict[str, Any]:
    calls = rig.mongo.collection("core_agent_calls")
    (call,) = list(await calls.find({"step_id": step_id}))
    return call


async def _at_work(rig: StepRig, client, request_id: str = "req-1", **body) -> str:
    """Send a Step and wait until its call has the agent's task id."""
    response = await rig.send(client, request_id, **body)
    assert response.status_code == 200, response.text
    async with asyncio.timeout(5):
        while (await _call(rig, request_id))["task_id"] is None:
            await asyncio.sleep(0.001)
    return response.json()["session_id"]


async def _ended(rig: StepRig, client, session_id: str) -> tuple[str, str | None]:
    await rig.settle()
    return _reads(await rig.step(client, session_id, "req-1"))


async def _stop(client, session_id: str, stop: str) -> None:
    path = f"/sessions/{session_id}"
    if stop == "delete":
        response = await client.delete(path)
    elif stop == "close":
        response = await client.post(f"{path}/close")
    else:
        response = await client.post(f"{path}/steps/req-1/cancel")
    assert response.status_code == 200, response.text


# -- the task's own end ----------------------------------------------------------


async def test_a_task_that_ended_while_hybro_was_down(make_held, make_rig, mongo):
    done = completed_task_payload(
        text="the report",
        artifacts=[
            {
                "artifactId": "a",
                "parts": [
                    {"raw": "YSxiCg==", "filename": "out.csv", "mediaType": "text/csv"},
                ],
            }
        ],
    )
    sleep = HeldSleep()
    rig, agent = await make_held(done, sleep=sleep)
    async with rig.client() as client:
        session_id = await _at_work(rig, client)
        reader = await open_stream(rig, session_id)
        first = await reader.event()
        assert _reads(first["data"]) == WORKING
        await rig.restart()
        await reader.close()
        await until(lambda: sleep.waits == [0.5])
        assert _reads(await rig.step(client, session_id, "req-1")) == WORKING
        resumed = await open_stream(
            rig, session_id, headers={"last-event-id": str(first["id"])}
        )
        sleep.release()
        event = await resumed.event()
        assert _reads(event["data"]) == COMPLETED
        await resumed.close()
        await rig.settle()
        step = await rig.step(client, session_id, "req-1")
        assert step["reply"] == "the report"
        (file,) = step["reply_files"]
        content = await client.get(
            f"/sessions/{session_id}/files/{file['file_id']}/content"
        )
        assert content.content == b"a,b\n"
        frames = await rig.frames(session_id)
        assert [_reads(f) for f in frames] == [WORKING, COMPLETED]
    call = await _call(rig)
    assert (call["state"], call["mode"], call["task_id"]) == (
        "done",
        "stream",
        "task-1",
    )
    assert len(agent.messages) == 1 and agent.stub.canceled_task_ids == []
    assert not rig.step_path.execution._running


async def test_a_task_that_cannot_be_parsed_after_a_restart(make_held):
    parts = [{"text": "the report"}, {"url": "", "filename": "out.csv"}]
    done = completed_task_payload(artifacts=[{"artifactId": "a", "parts": parts}])
    rig, agent = await make_held(done)
    async with rig.client() as client:
        session_id = await _at_work(rig, client)
        await rig.restart()
        assert await _ended(rig, client, session_id) == INTERRUPTED
    assert len(agent.stub.reads) == 1
    assert agent.stub.canceled_task_ids == ["task-1"]


async def test_a_task_still_at_work_over_two_restarts(make_held):
    sleep = HeldSleep()
    rig, agent = await make_held(AT_WORK, REPORT, sleep=sleep)
    async with rig.client() as client:
        session_id = await _at_work(rig, client)
        for restarts in (1, 2):
            await rig.restart()
            await until(lambda n=restarts: sleep.waits == [0.5] * n)
            assert _reads(await rig.step(client, session_id, "req-1")) == WORKING
        sleep.release()
        await until(lambda: len(sleep.waits) == 3)
        assert _reads(await rig.step(client, session_id, "req-1")) == WORKING
        sleep.release()
        assert await _ended(rig, client, session_id) == COMPLETED
    assert len(agent.messages) == 1 and agent.stub.canceled_task_ids == []


@pytest.mark.parametrize(
    ("reads", "end", "told"),
    [
        ([REFUSED] * 3 + [REPORT], COMPLETED, []),
        ([AT_WORK], ("failed", "agent_task_unfinished"), ["task-1"]),
        ([_question()], WAITING, []),
    ],
    ids=["ended", "at work", "asks"],
)
async def test_the_ceiling_after_a_long_stop(make_held, reads, end, told):
    """Hybro was off for longer than the ceiling; only a task still at work ends."""
    rig, agent = await make_held(*reads)
    async with rig.client() as client:
        session_id = await _at_work(rig, client)
        await rig.stop()
        await rig.set_call(session_id, sent_at=datetime.now(UTC) - timedelta(hours=200))
        await rig.restart()
        assert await _ended(rig, client, session_id) == end
    assert len(agent.stub.reads) == len(reads)
    assert agent.stub.canceled_task_ids == told


async def _off_for(rig: StepRig, session_id: str, seconds: float) -> None:
    """Stop Hybro, and start it again as if the last message were that old."""
    await rig.stop()
    await rig.set_call(
        session_id, sent_at=datetime.now(UTC) - timedelta(seconds=seconds)
    )
    await rig.restart()


@pytest.mark.parametrize(
    ("reads", "end", "told"),
    [
        ([REPORT], COMPLETED, []),
        ([REFUSED] * 3 + [REPORT], COMPLETED, []),
        ([AT_WORK], EXCEEDED, ["task-1"]),
        ([_question()], EXCEEDED, ["task-1"]),
        ([REFUSED] * 20, INTERRUPTED, ["task-1"]),
    ],
    ids=["ended", "starts after Hybro", "at work", "asks", "never starts"],
)
async def test_the_clients_limit_passed_while_hybro_was_down(
    make_held, reads, end, told
):
    """The time counts, and an answer that came meanwhile is kept."""
    rig, agent = await make_held(*reads)
    async with rig.client() as client:
        session_id = await _at_work(rig, client, time_limit_seconds=60)
        await _off_for(rig, session_id, 100)
        assert await _ended(rig, client, session_id) == end
    assert len(agent.stub.reads) == len(reads)
    assert agent.stub.canceled_task_ids == told


async def test_the_clients_limit_goes_on_after_a_restart(make_held):
    rig, agent = await make_held(AT_WORK, sleep=asyncio.sleep)
    async with rig.client() as client:
        session_id = await _at_work(rig, client, time_limit_seconds=60)
        await _off_for(rig, session_id, 59.5)
        assert await _ended(rig, client, session_id) == EXCEEDED
    assert agent.stub.canceled_task_ids == ["task-1"]


async def test_an_agent_that_starts_after_hybro(make_held):
    rig, agent = await make_held(*[REFUSED] * 5, AT_WORK, REPORT)
    async with rig.client() as client:
        session_id = await _at_work(rig, client)
        await rig.restart()
        assert await _ended(rig, client, session_id) == COMPLETED
    assert len(agent.stub.reads) == 7


@pytest.mark.parametrize(
    ("failures", "end", "told"),
    [(19, COMPLETED, []), (20, INTERRUPTED, ["task-1"])],
)
async def test_a_card_that_cannot_be_fetched_is_a_failed_read(
    make_held, failures, end, told
):
    """The new process has no card, so the first read fetches it."""
    rig, agent = await make_held(REPORT)
    async with rig.client() as client:
        session_id = await _at_work(rig, client)
        agent.stub.card_failures = ["transport"] * failures
        await rig.restart()
        assert await _ended(rig, client, session_id) == end
    assert len(agent.stub.reads) == (1 if end == COMPLETED else 0)
    assert agent.stub.canceled_task_ids == told


async def test_a_task_the_agent_lost(make_held):
    rig, agent = await make_held(UNKNOWN)
    async with rig.client() as client:
        session_id = await _at_work(rig, client)
        await rig.restart()
        assert await _ended(rig, client, session_id) == ("failed", "agent_task_lost")
    assert len(agent.stub.reads) == 1 and agent.stub.canceled_task_ids == []


async def test_the_start_waits_for_no_agent(make_held):
    rig, agent = await make_held(REPORT)
    async with rig.client() as client:
        session_id = await _at_work(rig, client)
        agent.stub.read_gate = asyncio.Event()
        await rig.restart()
        await until(lambda: len(agent.stub.reads) == 1)
        assert _reads(await rig.step(client, session_id, "req-1")) == WORKING
        agent.stub.read_gate.set()
        assert await _ended(rig, client, session_id) == COMPLETED


@pytest.mark.parametrize("mode", ["stream", "send"])
async def test_a_call_with_no_task_id_ends_at_the_start(make_rig, mongo, mode):
    make = streaming_stub if mode == "stream" else blocking_stub
    stub = make(gate=asyncio.Event())
    rig = await make_rig(mongo=mongo, stub=stub)
    async with rig.client() as client:
        session_id = (await rig.send(client)).json()["session_id"]
        await until(lambda: stub.send_count == 1)
        await rig.restart()
        # Not after a wait: before the routes serve.
        assert _reads(await rig.step(client, session_id, "req-1")) == INTERRUPTED
        assert not rig.step_path.execution._tasks
    assert stub.reads == [] and stub.canceled_task_ids == []


async def test_a_stop_during_the_end_commit(make_held):
    """The records stay running, and the next start reads the task's end again."""
    rig, agent = await make_held(REPORT)
    async with rig.client() as client:
        session_id = await _at_work(rig, client)
        held = CommitHold(rig.mongo, at="start")
        agent.release.set()
        await held.wait()
        await rig.restart()
        assert await _ended(rig, client, session_id) == COMPLETED
        frames = await rig.frames(session_id)
        assert [_reads(f) for f in frames] == [WORKING, COMPLETED]
    assert len(agent.stub.reads) == 1 and agent.stub.canceled_task_ids == []


async def test_a_failed_end_commit_and_the_next_start(make_held, step_clock):
    """The agent was not told, so the next start finds the task's own end."""
    rig, agent = await make_held(REPORT)
    async with rig.client() as client:
        session_id = await _at_work(rig, client, time_limit_seconds=60)
        rig.step_path.events.commit = AsyncMock(side_effect=RuntimeError("down"))
        step_clock.move(60)
        assert await _ended(rig, client, session_id) == WORKING
        assert agent.stub.canceled_task_ids == []
        await rig.restart()
        assert await _ended(rig, client, session_id) == COMPLETED


# -- a question ------------------------------------------------------------------


async def test_the_agent_asks_while_hybro_is_down(make_held):
    """Its first question, and then its second one, with nothing between them."""
    rig, agent = await make_held(_question("q-1"), ask_deadline_hours=1.0)
    async with rig.client() as client:
        session_id = await _at_work(rig, client)
        for n, text in ((1, "Oslo"), (2, "Rome")):
            agent.stub.task_answers["task-1"] = [_question(f"q-{n}")]
            await rig.restart()
            assert await _ended(rig, client, session_id) == WAITING
            question = (await rig.step(client, session_id, "req-1"))["question"]
            response = await rig.reply(
                client, session_id, question["question_id"], text=text
            )
            assert response.status_code == 200, response.text
            await until(lambda n=n: len(agent.messages) == n + 1)
        agent.release.set()
        assert await _ended(rig, client, session_id) == COMPLETED
    prompt, *answers = agent.messages
    assert "taskId" not in prompt
    assert [(m["taskId"], m["parts"][0]["text"]) for m in answers] == [
        ("task-1", "Oslo"),
        ("task-1", "Rome"),
    ]
    assert agent.stub.canceled_task_ids == []


@pytest.mark.parametrize("sent", [False, True], ids=["before", "during"])
@pytest.mark.parametrize(
    ("reads", "end", "told"),
    [
        ([_question()] * 20, INTERRUPTED, ["task-1"]),
        ([_question()] * 2 + [REPORT], COMPLETED, []),
    ],
    ids=["still asks", "ended"],
)
async def test_a_stop_around_the_send_of_an_answer(make_held, sent, reads, end, told):
    """The answer may have reached the agent, so it is never sent again."""
    rig, agent = await make_held(*reads, asks=1)
    async with rig.client() as client:
        session_id, question = await rig.asked(client)
        answer = rig.reply(client, session_id, question["question_id"], text="Oslo")
        if sent:
            assert (await answer).status_code == 200
            await until(lambda: agent.held == 1)
        else:
            hold = CommitHold(rig.mongo, at="committed")
            answering = asyncio.create_task(answer)
            await hold.wait()
            await rig.stop()
            hold.release.set()
            assert (await answering).status_code == 200
        await rig.restart()
        assert await _ended(rig, client, session_id) == end
        frames = await rig.frames(session_id)
        assert [_reads(f) for f in frames] == [WORKING, WAITING, WORKING, end]
    assert len(agent.messages) == 1 + sent
    assert len(agent.stub.reads) == len(reads)
    assert agent.stub.canceled_task_ids == told


async def test_the_time_used_before_a_question_counts(make_held, step_clock):
    """The time since the last message, on top of what was used before it; the
    answer's exchange gets what is left of the limit."""
    rig, agent = await make_held(_question("q-1"))
    async with rig.client() as client:
        session_id = await _at_work(rig, client, time_limit_seconds=200)
        await rig.set_call(session_id, used_seconds=50)
        await rig.stop()
        step_clock.move(100)
        await rig.restart()
        assert await _ended(rig, client, session_id) == WAITING
        assert (await _call(rig))["used_seconds"] == 150
        question = (await rig.step(client, session_id, "req-1"))["question"]
        await rig.reply(client, session_id, question["question_id"], text="Oslo")
        await until(lambda: len(agent.messages) == 2)
        step_clock.move(50)
        assert await _ended(rig, client, session_id) == EXCEEDED
    assert len(agent.messages) == 2
    assert agent.stub.canceled_task_ids == ["task-1"]


# -- a stop right after the start ------------------------------------------------


@pytest.mark.parametrize("during", ["wait", "read"])
@pytest.mark.parametrize("stop", ["cancel", "close", "delete"])
async def test_a_client_stops_a_recovered_call(make_held, caplog, stop, during):
    sleep = HeldSleep()
    rig, agent = await make_held(AT_WORK, sleep=sleep)
    async with rig.client() as client:
        session_id = await _at_work(rig, client)
        await rig.restart()
        await until(lambda: sleep.waits == [0.5])
        if during == "read":
            agent.stub.read_gate = asyncio.Event()
            sleep.release()
            await until(lambda: len(agent.stub.reads) == 1)
        reads = len(agent.stub.reads)
        await _stop(client, session_id, stop)
        await rig.settle()
        if stop != "delete":
            step = await rig.step(client, session_id, "req-1")
            assert _reads(step) == (CANCELED if stop == "cancel" else ("closed", None))
        else:
            assert list(await rig.mongo.collection("core_agent_calls").find({})) == []
    assert len(agent.stub.reads) == reads
    assert agent.stub.canceled_task_ids == ["task-1"]
    assert _lines(caplog, "step_write_dropped") == []
    assert not rig.step_path.execution._running


async def test_a_stop_before_the_recovered_task_begins(make_held):
    """No route comes this early; the agent is told once anyway."""
    rig, agent = await make_held(AT_WORK)
    async with rig.client() as client:
        await _at_work(rig, client)
        await rig.stop()
        rig.build()
        execution = rig.step_path.execution
        (call,) = [call async for call in execution.unended()]
        execution.recover(call, time_limit=None)
        execution.stop_call(call.call_id)
        await rig.settle()
    assert agent.stub.reads == [] and agent.stub.canceled_task_ids == ["task-1"]
    assert not execution._running


async def test_the_end_a_read_found_beats_a_later_cancel(make_held, caplog):
    sleep = HeldSleep()
    rig, agent = await make_held(REPORT, sleep=sleep)
    async with rig.client() as client:
        session_id = await _at_work(rig, client)
        await rig.restart()
        await until(lambda: sleep.waits == [0.5])
        held = CommitHold(rig.mongo, at="start")
        canceling = asyncio.create_task(_stop(client, session_id, "cancel"))
        await held.wait()
        sleep.release()
        await rig.settle()
        held.release.set()
        await canceling
        assert await _ended(rig, client, session_id) == COMPLETED
    (dropped,) = _lines(caplog, "step_write_dropped")
    assert (dropped.change, dropped.why) == ("cancel", "lost")
    assert agent.stub.canceled_task_ids == []


# -- the pass --------------------------------------------------------------------


async def test_the_pass_over_every_kind_of_call(make_rig, mongo, caplog):
    """One ended, one waiting, one with a task id and one without."""
    stub = streaming_stub(
        script=[
            [{"task": completed_task_payload(task_id="t-ended")}],
            [{"task": input_required_task_payload(task_id="t-waiting")}],
            [{"statusUpdate": text_status_update()}],
        ]
    )
    sleep = HeldSleep()
    stub.task_answers["task-1"] = [REPORT]
    rig = await make_rig(mongo=mongo, stub=stub, sleep=sleep)
    async with rig.client() as client:
        session_id = (await rig.send(client, "ended")).json()["session_id"]
        await rig.settle()
        await rig.send(client, "waiting", session_id=session_id)
        await rig.settle()
        await _at_work(rig, client, session_id=session_id)
        stub.gate = asyncio.Event()
        await rig.send(client, "no-id", session_id=session_id)
        await until(lambda: stub.send_count == 4)
        kept = [await _call(rig, step_id) for step_id in ("ended", "waiting")]
        caplog.clear()
        await rig.restart()
        states = {
            step_id: _reads(await rig.step(client, session_id, step_id))
            for step_id in ("ended", "waiting", "req-1", "no-id")
        }
        assert states == {
            "ended": COMPLETED,
            "waiting": WAITING,
            "req-1": WORKING,
            "no-id": INTERRUPTED,
        }
        await until(lambda: 0.5 in sleep.waits)
        sleep.release()
        assert await _ended(rig, client, session_id) == COMPLETED
        assert [await _call(rig, s) for s in ("ended", "waiting")] == kept
    (line,) = _lines(caplog, "step_start_pass_finished")
    assert (line.interrupted, line.followed) == (1, 1)
    # The fields of a line are in its record, not in ``caplog.text``.
    assert not any("the report" in repr(vars(r)) for r in caplog.records)


async def test_a_start_that_fails_after_it_recovered_a_call(make_rig, mongo):
    """That call stays running, its agent is not told, and the next start goes on."""
    stub = streaming_stub(script=[[{"statusUpdate": text_status_update()}]])
    stub.task_answers["task-1"] = [REPORT]
    rig = await make_rig(mongo=mongo, stub=stub, sleep=HeldSleep())
    async with rig.client() as client:
        session_id = await _at_work(rig, client)
        stub.gate = asyncio.Event()
        await rig.send(client, "no-id", session_id=session_id)
        await until(lambda: stub.send_count == 2)
        await rig.stop()
        rig.build()
        execution, unended = rig.step_path.execution, []
        async for call in execution.unended():
            unended.append(call)
        unended.sort(key=lambda call: call.task_id is None)

        async def in_order():
            for call in unended:
                yield call

        execution.unended = in_order
        commit = rig.step_path.events.commit
        rig.step_path.events.commit = AsyncMock(side_effect=RuntimeError("down"))
        with pytest.raises(RuntimeError):
            await rig.start()
        rig.step_path.events.commit = commit
        assert list(execution._running) == [unended[0].call_id]
        await rig.stop()
        assert [(await _call(rig, s))["state"] for s in ("req-1", "no-id")] == [
            "running",
            "running",
        ]
        assert stub.reads == [] and stub.canceled_task_ids == []
        rig._options["sleep"] = AsyncMock()
        await rig.restart()
        assert await _ended(rig, client, session_id) == COMPLETED
        step = await rig.step(client, session_id, "no-id")
        assert _reads(step) == INTERRUPTED
