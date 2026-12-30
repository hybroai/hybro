"""Hybro follows a task that its exchange left open: it reads the task from the
agent until it ends, asks, or cannot be read, and sends nothing again."""

from __future__ import annotations

import asyncio
import base64
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from starlette.responses import HTMLResponse, JSONResponse, Response

from a2a_adapter import artifact_storage, bounded_http, remote_task, step_call
from a2a_adapter.address_policy import AddressRefusedError
from common.a2a_constants import HYBRO_A2A_ERROR_METADATA_KEY
from execution import call as execution_call
from tests._core_mongo import MONGO_KINDS, core_mongo
from tests._step_rig import (
    AGENT_URL,
    CommitHold,
    HeldAgent,
    HeldSleep,
    StepClock,
    StepRig,
    blocking_stub,
    streaming_stub,
    until,
)
from tests.fakes.a2a_v1_agent import (
    completed_task_payload,
    input_required_task_payload,
    text_artifact_update,
    text_status_update,
)

WORKING = ("working", None)
COMPLETED = ("completed", None)
CANCELED = ("failed", "canceled:client_canceled")
MODES = ["stream", "send"]
AT_WORK = {
    "id": "task-1",
    "contextId": "ctx-1",
    "status": {"state": "TASK_STATE_WORKING"},
}
UNKNOWN = {"error": {"code": -32001, "message": "no such task"}}
NO_METHOD = {"error": {"code": -32601, "message": "no such method"}}
CSV = {
    "raw": base64.b64encode(b"a,b\n").decode(),
    "filename": "out.csv",
    "mediaType": "text/csv",
}


@pytest.fixture(params=MONGO_KINDS)
async def mongo(request):
    async with core_mongo(request.param) as mongo:
        yield mongo


def _leaves_open(mode: str = "send", *reads: Any):
    """An agent whose exchange ends with the task at work, and then reads so."""
    if mode == "send":
        stub = blocking_stub(send_result={"task": AT_WORK})
    else:
        stub = streaming_stub(frames=[{"statusUpdate": text_status_update()}])
    stub.task_answers["task-1"] = list(reads) or [AT_WORK]
    return stub


def _reads(step: dict) -> tuple[str, str | None]:
    return step["state"], step["reason"]


def _dropped(caplog) -> list[tuple[str, str]]:
    return [
        (r.change, r.why)
        for r in caplog.records
        if r.getMessage() == "step_write_dropped"
    ]


def _ended_line(caplog) -> Any:
    (line,) = [r for r in caplog.records if r.getMessage() == "step_call_ended"]
    return line


async def _call(rig: StepRig) -> dict:
    (call,) = list(await rig.mongo.collection("core_agent_calls").find({}))
    return call


async def _send(rig: StepRig, client, **body: Any) -> str:
    response = await rig.send(client, **body)
    assert response.status_code == 200, response.text
    return response.json()["session_id"]


async def _ran(rig: StepRig) -> dict:
    """The one Step of this rig, sent and ended."""
    async with rig.client() as client:
        session_id = await _send(rig, client)
        await rig.settle()
        return await rig.step(client, session_id, "req-1")


async def _ran_past(
    rig: StepRig, sleep: HeldSleep, step_clock: StepClock, seconds: float, **body: Any
) -> dict:
    """The one Step of this rig, whose task is read again ``seconds`` later."""
    async with rig.client() as client:
        session_id = await _send(rig, client, **body)
        await until(lambda: len(sleep.waits) == 1)
        step_clock.move(seconds)
        # The due timers run before the read.
        await asyncio.sleep(0.001)
        sleep.release()
        await rig.settle()
        return await rig.step(client, session_id, "req-1")


async def _stop(client, session_id: str, stop: str) -> None:
    path = f"/sessions/{session_id}"
    if stop == "delete":
        response = await client.delete(path)
    elif stop == "close":
        response = await client.post(f"{path}/close")
    else:
        response = await client.post(f"{path}/steps/req-1/cancel")
    assert response.status_code == 200, response.text


# -- to the task's end -----------------------------------------------------------


@pytest.mark.parametrize("mode", MODES)
async def test_a_task_left_at_work_is_read_to_its_end(make_rig, mode):
    sleep = HeldSleep()
    stub = _leaves_open(mode, AT_WORK, completed_task_payload(text="the report"))
    rig = await make_rig(stub=stub, sleep=sleep)
    async with rig.client() as client:
        session_id = await _send(rig, client)
        await until(lambda: sleep.waits == [0.5])
        assert _reads(await rig.step(client, session_id, "req-1")) == WORKING
        call = await _call(rig)
        assert (call["state"], call["task_id"], call["context_id"], call["mode"]) == (
            "running",
            "task-1",
            "ctx-1",
            mode,
        )
        sleep.release()
        await until(lambda: len(sleep.waits) == 2)
        assert _reads(await rig.step(client, session_id, "req-1")) == WORKING
        sleep.release()
        await rig.settle()
        step = await rig.step(client, session_id, "req-1")
        assert (_reads(step), step["reply"]) == (COMPLETED, "the report")
        frames = await rig.frames(session_id)
        assert [_reads(f) for f in frames] == [WORKING, COMPLETED]
    assert (await _call(rig))["state"] == "done"
    assert (stub.send_count, len(stub.reads)) == (1, 2)
    assert stub.canceled_task_ids == []
    # The history holds the prompt's files.
    assert stub.reads == [{"id": "task-1", "historyLength": 0}] * 2


async def test_the_files_of_a_task_read_to_its_end(make_rig):
    done = completed_task_payload(
        artifacts=[{"artifactId": "a", "parts": [{"text": "Here."}, CSV]}]
    )
    rig = await make_rig(stub=_leaves_open("stream", AT_WORK, done))
    async with rig.client() as client:
        session_id = await _send(rig, client)
        await rig.settle()
        step = await rig.step(client, session_id, "req-1")
        assert _reads(step) == COMPLETED
        (file,) = step["reply_files"]
        content = await client.get(
            f"/sessions/{session_id}/files/{file['file_id']}/content"
        )
        assert (file["name"], content.content) == ("out.csv", b"a,b\n")


@pytest.mark.parametrize("state", ["failed", "rejected", "canceled"])
async def test_every_other_end_of_the_task(make_rig, state):
    done = completed_task_payload(text="no", artifacts=[])
    done["status"]["state"] = f"TASK_STATE_{state.upper()}"
    done["status"]["message"]["metadata"] = {
        HYBRO_A2A_ERROR_METADATA_KEY: {"code": "quota", "message": "Out of quota"}
    }
    rig = await make_rig(stub=_leaves_open("send", AT_WORK, done))
    step = await _ran(rig)
    assert _reads(step) == ("failed", f"agent_{state}")
    assert step["error"]["agent_code"] == "quota"
    assert step["error"]["agent_message"] == "Out of quota"
    assert rig.stub.canceled_task_ids == []


async def test_a_task_that_a_read_finds_failed_gives_its_status_text(make_rig):
    done = completed_task_payload(text="In use by another.", artifacts=[])
    done["status"]["state"] = "TASK_STATE_FAILED"
    step = await _ran(await make_rig(stub=_leaves_open("send", AT_WORK, done)))
    assert _reads(step) == ("failed", "agent_failed")
    assert step["error"]["agent_code"] is None
    assert step["error"]["agent_message"] == "In use by another."


# -- the schedule and giving up --------------------------------------------------

UNPARSABLE = {"statusUpdate": text_status_update() | {"final": False}}
# The SDK reads it; Hybro's own model of a frame does not.
MALFORMED = {"artifactUpdate": text_artifact_update()}
MALFORMED["artifactUpdate"]["artifact"]["parts"] = [{"url": "", "filename": "secret"}]
LOST = ("failed", "agent_task_lost")
LOST_TEXT = "The agent no longer has this task. Send the request again."
# How the exchange ended, and the code when following gives up.
ROWS = {
    "reply": "agent_task_unfinished",
    "stream": "agent_task_unfinished",
    "broke": "delivery_uncertain",
    "unparsable": "agent_call_error",
    "malformed": "agent_call_error",
    "refused": "agent_error_response",
}


async def _followed(make_rig, row: str, *reads: Any, **kwargs: Any):
    """The ended Step of an exchange that left its task open as in ``row``."""
    transport = None
    if row in ("reply", "stream"):
        stub = _leaves_open("send" if row == "reply" else "stream")
    elif row == "refused":
        # Only an answer that is refused has a task: its question named it.
        stub = streaming_stub(
            script=[
                [{"task": input_required_task_payload()}],
                {"error": {"code": -32603, "message": "internal"}},
            ]
        )
    else:
        frames = [{"statusUpdate": text_status_update()}]
        frames += {"unparsable": [UNPARSABLE], "malformed": [MALFORMED]}.get(row, [])
        agent = HeldAgent(opening=frames)
        agent.failure = httpx.ReadError("reset")
        agent.release.set()
        stub, transport = agent.stub, agent.transport
    stub.task_answers["task-1"] = list(reads)
    rig = await make_rig(stub=stub, transport=transport, **kwargs)
    async with rig.client() as client:
        if row == "refused":
            session_id, question = await rig.asked(client)
            await rig.reply(client, session_id, question["question_id"], text="Oslo")
        else:
            session_id = await _send(rig, client)
        await rig.settle()
        step = await rig.step(client, session_id, "req-1")
    assert stub.send_count == (2 if row == "refused" else 1)
    return rig, step


@pytest.mark.parametrize("row", ROWS)
async def test_each_open_end_is_followed_to_the_tasks_own(make_rig, row):
    done = completed_task_payload(text="the report")
    rig, step = await _followed(make_rig, row, AT_WORK, done)
    assert (_reads(step), step["reply"]) == (COMPLETED, "the report")
    assert len(rig.stub.reads) == 2


@pytest.mark.parametrize("row", ROWS)
async def test_a_task_the_agent_does_not_know_ends_at_once(make_rig, row):
    rig, step = await _followed(make_rig, row, UNKNOWN)
    assert _reads(step) == LOST
    assert step["error"]["message"] == LOST_TEXT
    assert len(rig.stub.reads) == 1
    assert rig.stub.canceled_task_ids == []


@pytest.mark.parametrize("row", ROWS)
async def test_a_task_seen_at_work_and_then_lost(make_rig, row):
    rig, step = await _followed(make_rig, row, AT_WORK, UNKNOWN)
    assert _reads(step) == LOST
    assert step["error"]["message"] == LOST_TEXT
    assert len(rig.stub.reads) == 2
    assert rig.stub.canceled_task_ids == []


@pytest.mark.parametrize("row", ROWS)
async def test_a_task_that_cannot_be_read(make_rig, caplog, row):
    caplog.set_level(logging.INFO)
    rig, step = await _followed(make_rig, row, NO_METHOD)
    assert _reads(step) == ("failed", ROWS[row])
    assert len(rig.stub.reads) == 20
    assert rig.stub.canceled_task_ids == ["task-1"]
    if row != "refused":
        assert _ended_line(caplog).error_class == "MethodNotFoundError"


# Completed tasks that hold a good answer and something Hybro cannot parse: its
# own model refuses the first, the SDK the second.
UNREADABLE = {
    "ValidationError": completed_task_payload(
        text="the report",
        artifacts=[
            {
                "artifactId": "a",
                "parts": [{"text": "the report"}, {"url": "", "filename": "secret"}],
            }
        ],
    ),
    "ParseError": completed_task_payload(text="the report") | {"secret": True},
}


@pytest.mark.parametrize("error_class", UNREADABLE)
@pytest.mark.parametrize("row", ROWS)
async def test_a_task_that_cannot_be_parsed_is_read_once(
    make_rig, caplog, row, error_class
):
    """The next read would show the same task."""
    caplog.set_level(logging.INFO)
    rig, step = await _followed(make_rig, row, UNREADABLE[error_class])
    assert (_reads(step), step["reply"]) == (("failed", ROWS[row]), None)
    assert len(rig.stub.reads) == 1
    # What the task does is not known, so its agent is told.
    assert rig.stub.canceled_task_ids == ["task-1"]
    if row != "refused":
        assert _ended_line(caplog).error_class == error_class
    assert "secret" not in caplog.text + str(step)


@pytest.mark.parametrize(
    "answer",
    [
        HTMLResponse("<html>busy</html>"),
        HTMLResponse("<html>busy</html>", 502),
        JSONResponse({"error": "Unauthorized"}, 401),
        Response(b"{", media_type="application/json"),
        Response(b""),
        JSONResponse({"detail": "busy"}),
    ],
    ids=["html", "502", "401", "cut", "empty", "not-an-answer"],
)
async def test_what_is_no_answer_of_the_agent_is_read_again(make_rig, answer):
    """A proxy in front of the agent, for example, while the agent starts."""
    done = completed_task_payload(text="the report")
    rig = await make_rig(stub=_leaves_open("send", answer, answer, done))
    step = await _ran(rig)
    assert (_reads(step), step["reply"]) == (COMPLETED, "the report")
    assert len(rig.stub.reads) == 3


@pytest.mark.parametrize(
    ("row", "code", "error_class"),
    [
        ("malformed", "agent_call_error", "ValidationError"),
        ("broke", "delivery_uncertain", "A2AClientError"),
    ],
)
async def test_what_ended_a_followed_exchange_is_logged(
    make_rig, caplog, row, code, error_class
):
    """The read's own end takes its place, so nothing else says it."""
    caplog.set_level(logging.INFO)
    await _followed(make_rig, row, completed_task_payload(text="the report"))
    (line,) = [r for r in caplog.records if r.getMessage() == "step_call_followed"]
    assert (line.code, line.error_class) == (code, error_class)
    assert _ended_line(caplog).state == "done"
    # Never what the agent sent, or the error's text.
    assert "secret" not in caplog.text and "reset" not in caplog.text


async def test_a_read_of_a_refused_address_is_the_last(make_rig, caplog):
    """The address changed after the send: no later read may dial it."""
    caplog.set_level(logging.INFO)
    rig = await make_rig(stub=_leaves_open("send", AddressRefusedError("refused")))
    assert _reads(await _ran(rig)) == ("failed", "agent_address_refused")
    assert len(rig.stub.reads) == 1
    assert rig.stub.canceled_task_ids == []
    assert _ended_line(caplog).error_class == "AddressRefusedError"


@pytest.mark.parametrize("case", ["reply", "stream", "broke", "unparsable", "error"])
async def test_an_exchange_that_names_no_task_ends_at_once(make_rig, case):
    bare = text_status_update()
    del bare["taskId"], bare["contextId"]
    options: dict[str, Any] = {}
    if case == "reply":
        stub = blocking_stub(send_result={"task": {"status": AT_WORK["status"]}})
    elif case == "stream":
        stub = streaming_stub(frames=[{"statusUpdate": bare}])
    elif case == "error":
        stub = streaming_stub(stream_error={"code": -32603, "message": "internal"})
    else:
        last = [{"statusUpdate": bare | {"final": False}}] * (case == "unparsable")
        agent = HeldAgent(opening=[{"statusUpdate": bare}, *last])
        agent.failure = httpx.ReadError("reset")
        agent.release.set()
        stub, options["transport"] = agent.stub, agent.transport
    rig = await make_rig(stub=stub, **options)
    step = await _ran(rig)
    code = ROWS["refused" if case == "error" else case]
    assert _reads(step) == ("failed", code)
    assert stub.reads == [] and stub.canceled_task_ids == []
    assert rig.sleeps == []


async def test_the_waits_grow_by_a_tenth_to_thirty_seconds(make_rig):
    """So an end is seen late by about a tenth of the time the agent worked."""
    done = completed_task_payload()
    rig = await make_rig(stub=_leaves_open("send", *[AT_WORK] * 50, done))
    assert _reads(await _ran(rig)) == COMPLETED
    grown = [min(0.5 * 1.1**n, 30) for n in range(51)]
    assert rig.sleeps == pytest.approx(grown)
    assert rig.sleeps[-1] == 30


async def test_the_waits_double_after_failed_reads(make_rig):
    down = [httpx.ReadError("down")] * 7
    done = completed_task_payload()
    rig = await make_rig(stub=_leaves_open("send", *down, AT_WORK, done))
    assert _reads(await _ran(rig)) == COMPLETED
    assert rig.sleeps == [0.5, 1, 2, 4, 8, 16, 30, 30, 30]


async def test_no_wait_goes_past_the_end_time(make_rig, step_clock):
    sleep = HeldSleep()
    done = completed_task_payload()
    stub = _leaves_open("send", AT_WORK, AT_WORK, done)
    rig = await make_rig(stub=stub, sleep=sleep, wait_ceiling_hours=1)
    async with rig.client() as client:
        session_id = await _send(rig, client)
        await until(lambda: len(sleep.waits) == 1)
        step_clock.move(3599.75)
        sleep.release()
        await until(lambda: len(sleep.waits) == 2)
        assert sleep.waits == [0.5, 0.25]
        step_clock.move(0.25)
        # The due timers run before the read at the end time, which is the last.
        await asyncio.sleep(0.001)
        sleep.release()
        await rig.settle()
        step = await rig.step(client, session_id, "req-1")
        assert _reads(step) == ("failed", "agent_task_unfinished")
    assert len(stub.reads) == 2 and stub.canceled_task_ids == ["task-1"]


async def test_twenty_failed_reads_in_a_row_are_the_end(make_rig, caplog):
    caplog.set_level(logging.INFO)
    rig = await make_rig(stub=_leaves_open("send", AT_WORK, httpx.ReadError("down")))
    step = await _ran(rig)
    assert _reads(step) == ("failed", "agent_task_unfinished")
    assert len(rig.stub.reads) == 21
    assert rig.stub.canceled_task_ids == ["task-1"]
    assert _ended_line(caplog).error_class == "A2AClientError"


async def test_a_read_that_hangs_is_a_failed_one(make_rig, monkeypatch):
    monkeypatch.setattr(step_call, "READ_SECONDS", 0.01)
    rig = await make_rig(stub=_leaves_open())
    rig.stub.read_gate = asyncio.Event()
    assert _reads(await _ran(rig)) == ("failed", "agent_task_unfinished")
    assert rig.stub.canceled_task_ids == ["task-1"]


async def test_a_read_fetches_a_card_the_call_does_not_have(make_rig):
    await make_rig(stub=_leaves_open())
    progress = step_call.CallProgress(task_id="task-1")
    reply = await step_call.read(progress, agent_url=AGENT_URL)
    assert (reply.state, progress.context_id) == ("working", "ctx-1")
    assert progress.card is not None


@pytest.mark.parametrize("ends", [False, True], ids=["at work", "ended"])
@pytest.mark.parametrize("during", ["exchange", "read"])
async def test_a_reply_hybro_cannot_take_ends_the_call(
    make_rig, monkeypatch, during, ends
):
    """A bug of Hybro's own never leaves a call running with nothing after it."""
    task = completed_task_payload() if ends else input_required_task_payload()
    stub = _leaves_open("send", task)
    if during == "exchange":
        stub.send_result = {"task": task}
    name = "_outcome" if ends else "_asked"
    monkeypatch.setattr(execution_call, name, MagicMock(side_effect=RuntimeError))
    rig = await make_rig(stub=stub)
    assert _reads(await _ran(rig)) == ("failed", "agent_call_error")
    # A question of the exchange may go on, so it is read, and fails again.
    assert len(stub.reads) == (0 if ends and during == "exchange" else 1)
    assert stub.canceled_task_ids == ([] if ends else ["task-1"])


async def test_a_good_read_starts_the_count_again(make_rig):
    down = [httpx.ReadError("down")] * 19
    done = completed_task_payload()
    rig = await make_rig(stub=_leaves_open("send", *down, AT_WORK, *down, done))
    assert _reads(await _ran(rig)) == COMPLETED
    assert len(rig.stub.reads) == 40
    assert rig.stub.canceled_task_ids == []


async def test_the_owners_ceiling_ends_a_task_that_never_does(make_rig, step_clock):
    sleep = HeldSleep()
    rig = await make_rig(stub=_leaves_open(), sleep=sleep, wait_ceiling_hours=1)
    step = await _ran_past(rig, sleep, step_clock, 3600)
    assert _reads(step) == ("failed", "agent_task_unfinished")
    assert rig.stub.canceled_task_ids == ["task-1"]


async def test_the_ceiling_counts_from_the_last_message(make_rig):
    """A question may wait for longer than the ceiling."""
    asks = input_required_task_payload()
    stub = _leaves_open("send", asks)
    rig = await make_rig(stub=stub)
    async with rig.client() as client:
        session_id, question = await rig.asked(client)
        old = datetime.now(UTC) - timedelta(hours=200)
        await rig.set_call(session_id, started_at=old, sent_at=old)
        stub.task_answers["task-1"] = [AT_WORK, completed_task_payload()]
        await rig.reply(client, session_id, question["question_id"], text="Oslo")
        await rig.settle()
        assert _reads(await rig.step(client, session_id, "req-1")) == COMPLETED


async def test_the_ceiling_does_not_drop_a_task_that_ended(make_rig, step_clock):
    sleep = HeldSleep()
    stub = _leaves_open("send", completed_task_payload())
    rig = await make_rig(stub=stub, sleep=sleep, wait_ceiling_hours=1)
    assert _reads(await _ran_past(rig, sleep, step_clock, 3601)) == COMPLETED


async def test_a_task_over_the_transport_cap(make_rig, monkeypatch):
    def capped(**kwargs):
        return bounded_http.bounded_client(**kwargs, max_bytes=2000)

    monkeypatch.setattr(remote_task, "bounded_client", capped)
    large = completed_task_payload(text="x" * 4000)
    rig = await make_rig(stub=_leaves_open("send", large))
    assert _reads(await _ran(rig)) == ("failed", "agent_file_unusable")
    assert len(rig.stub.reads) == 1
    assert rig.stub.canceled_task_ids == ["task-1"]


async def test_an_ended_task_with_too_many_files(make_rig):
    done = completed_task_payload(artifacts=[{"artifactId": "a", "parts": [CSV] * 21}])
    rig = await make_rig(stub=_leaves_open("send", done))
    assert _reads(await _ran(rig)) == ("failed", "agent_file_unusable")
    assert rig.stub.canceled_task_ids == []


async def test_a_task_id_that_was_not_stored_is_tried_at_the_next_read(
    make_rig, caplog
):
    sleep = HeldSleep()
    rig = await make_rig(stub=_leaves_open(), sleep=sleep)
    hold = CommitHold(rig.mongo, at="start", skip=1)
    async with rig.client() as client:
        await _send(rig, client)
        await hold.wait()
        rig.mongo.fail_commit = RuntimeError("store down")
        hold.release.set()
        await until(lambda: sleep.waits == [0.5])
        assert (await _call(rig))["task_id"] is None
        sleep.release()
        await until(lambda: len(sleep.waits) == 2)
        assert (await _call(rig))["task_id"] == "task-1"
    assert _dropped(caplog) == [("task_id", "failed")]


# -- a question ------------------------------------------------------------------


@pytest.mark.parametrize("mode", MODES)
async def test_a_question_read_while_following(make_rig, mode):
    stub = _leaves_open(mode, AT_WORK, input_required_task_payload())
    rig = await make_rig(stub=stub)
    async with rig.client() as client:
        session_id, question = await rig.asked(client)
        assert question["text"] == "Which city?"
        stub.task_answers["task-1"] = [AT_WORK, completed_task_payload()]
        await rig.reply(client, session_id, question["question_id"], text="Oslo")
        await rig.settle()
        assert _reads(await rig.step(client, session_id, "req-1")) == COMPLETED
    prompt, answer = stub.messages
    assert "taskId" not in prompt and answer["taskId"] == "task-1"
    assert (answer["contextId"], stub.send_count) == ("ctx-1", 2)
    assert stub.canceled_task_ids == []


# -- a stop ----------------------------------------------------------------------


@pytest.mark.parametrize("during", ["wait", "read"])
@pytest.mark.parametrize("stop", ["cancel", "close", "delete"])
async def test_a_stop_while_following(make_rig, mongo, caplog, stop, during):
    sleep, stub = HeldSleep(), _leaves_open()
    rig = await make_rig(stub=stub, sleep=sleep, mongo=mongo)
    async with rig.client() as client:
        session_id = await _send(rig, client)
        await until(lambda: sleep.waits == [0.5])
        if during == "read":
            stub.read_gate = asyncio.Event()
            sleep.release()
            await until(lambda: len(stub.reads) == 1)
        reads = len(stub.reads)
        await _stop(client, session_id, stop)
        await rig.settle()
        if stop != "delete":
            step = await rig.step(client, session_id, "req-1")
            assert _reads(step) == (CANCELED if stop == "cancel" else ("closed", None))
        else:
            assert list(await rig.mongo.collection("core_agent_calls").find({})) == []
    assert len(stub.reads) == reads
    assert stub.canceled_task_ids == ["task-1"]
    assert _dropped(caplog) == []
    assert not rig.step_path.execution._running


@pytest.mark.parametrize("first", ["end", "cancel"])
async def test_a_tasks_end_against_a_cancel(make_rig, mongo, caplog, first):
    sleep = HeldSleep()
    stub = _leaves_open("send", completed_task_payload())
    rig = await make_rig(stub=stub, sleep=sleep, mongo=mongo)
    async with rig.client() as client:
        session_id = await _send(rig, client)
        await until(lambda: sleep.waits == [0.5])
        held = CommitHold(rig.mongo, at="start")
        if first == "end":
            canceling = asyncio.create_task(_stop(client, session_id, "cancel"))
            await held.wait()
            sleep.release()
            await rig.settle()
            held.release.set()
            await canceling
        else:
            sleep.release()
            await held.wait()
            await _stop(client, session_id, "cancel")
            held.release.set()
        await rig.settle()
        end = COMPLETED if first == "end" else CANCELED
        assert _reads(await rig.step(client, session_id, "req-1")) == end
        frames = await rig.frames(session_id)
        assert [_reads(f) for f in frames] == [WORKING, end]
    lost = "cancel" if first == "end" else "end"
    assert _dropped(caplog) == [(lost, "lost")]
    # The task ended by itself, whoever committed first.
    assert stub.canceled_task_ids == []


async def test_a_shutdown_in_the_moment_of_a_stop_lets_the_call_go(make_rig, caplog):
    """Both cancel the call's task; the shutdown must not wait for the agent."""
    rig = await make_rig(stub=_leaves_open(), sleep=(sleep := HeldSleep()))
    async with rig.client() as client:
        await _send(rig, client)
        await until(lambda: sleep.waits == [0.5])
        execution = rig.step_path.execution
        (task,) = execution._tasks
        execution.stop_call((await _call(rig))["call_id"])
        await execution.stop()
    assert task.cancelled()
    assert rig.stub.canceled_task_ids == []


async def test_a_shutdown_while_following(make_rig, caplog):
    sleep = HeldSleep()
    rig = await make_rig(stub=_leaves_open(), sleep=sleep)
    async with rig.client() as client:
        session_id = await _send(rig, client)
        await until(lambda: sleep.waits == [0.5])
        await rig.step_path.execution.stop()
        assert _reads(await rig.step(client, session_id, "req-1")) == WORKING
    call = await _call(rig)
    assert (call["state"], call["task_id"]) == ("running", "task-1")
    assert rig.stub.canceled_task_ids == [] and rig.stub.reads == []
    assert _dropped(caplog) == []


# -- the time limit ----------------------------------------------------------------

EXCEEDED = ("failed", "time_limit_exceeded")
MINUTE = {"time_limit_seconds": 60}


@pytest.mark.parametrize(
    "reads", [[AT_WORK], [AT_WORK, httpx.ReadError("down")]], ids=["at work", "down"]
)
@pytest.mark.parametrize("mode", MODES)
async def test_the_clients_limit_covers_what_follows(make_rig, step_clock, mode, reads):
    """Also when the agent cannot be read at that time."""
    sleep = HeldSleep()
    rig = await make_rig(stub=_leaves_open(mode, *reads), sleep=sleep)
    async with rig.client() as client:
        session_id = await _send(rig, client, **MINUTE)
        await until(lambda: len(sleep.waits) == 1)
        step_clock.move(59)
        sleep.release()
        await until(lambda: len(sleep.waits) == 2)
        assert _reads(await rig.step(client, session_id, "req-1")) == WORKING
        step_clock.move(1)
        sleep.release()
        await rig.settle()
        assert _reads(await rig.step(client, session_id, "req-1")) == EXCEEDED
        (step,) = (await client.get(f"/sessions/{session_id}/steps")).json()["steps"]
        assert step["duration_ms"] == 60_000
    assert len(rig.stub.reads) == 2
    assert rig.stub.canceled_task_ids == ["task-1"]


async def test_an_end_read_after_the_limit_is_the_result(make_rig, step_clock):
    sleep = HeldSleep()
    stub = _leaves_open("send", completed_task_payload())
    rig = await make_rig(stub=stub, sleep=sleep)
    assert _reads(await _ran_past(rig, sleep, step_clock, 61, **MINUTE)) == COMPLETED


async def test_a_question_read_after_the_limit_is_not_asked(make_rig, step_clock):
    """No answer to it could be sent."""
    sleep = HeldSleep()
    stub = _leaves_open("send", input_required_task_payload())
    rig = await make_rig(stub=stub, sleep=sleep)
    assert _reads(await _ran_past(rig, sleep, step_clock, 61, **MINUTE)) == EXCEEDED
    frames = await rig.frames((await _call(rig))["session_id"])
    assert [_reads(f) for f in frames] == [WORKING, EXCEEDED]
    assert list(await rig.mongo.collection("core_questions").find({})) == []
    assert stub.canceled_task_ids == ["task-1"]


async def test_the_owners_request_limit_does_not_cover_what_follows(make_rig):
    """An agent that acknowledged at once, and ended after the limit."""
    done = completed_task_payload()

    async def slow(_seconds: float) -> None:
        await asyncio.sleep(0.25)

    rig = await make_rig(
        stub=_leaves_open("send", AT_WORK, done), sleep=slow, request_limit=0.2
    )
    async with rig.client() as client:
        session_id = await _send(rig, client)
        await rig.settle()
        assert _reads(await rig.step(client, session_id, "req-1")) == COMPLETED
        (step,) = (await client.get(f"/sessions/{session_id}/steps")).json()["steps"]
        # The agent worked all that time.
        assert step["duration_ms"] >= 500


async def test_a_file_fetched_after_following_has_its_own_limit(
    make_rig, monkeypatch, step_clock
):
    fetching, fetch = asyncio.Event(), asyncio.Event()

    async def fetched(uri: str, limit: int):
        fetching.set()
        await fetch.wait()
        return b"x", "text/plain"

    monkeypatch.setattr(artifact_storage, "fetch_remote_file", fetched)
    linked = {"url": "https://files.example/r.txt", "filename": "r.txt"}
    agent = HeldAgent()
    agent.failure = httpx.ReadError("reset")
    agent.stub.task_answers["task-1"] = [
        completed_task_payload(artifacts=[{"artifactId": "a", "parts": [linked]}])
    ]
    rig = await make_rig(stub=agent.stub, transport=agent.transport)
    async with rig.client() as client:
        session_id = await _send(rig, client, **MINUTE)
        await until(lambda: agent.held == 1)
        agent.release.set()
        await until(fetching.is_set)
        step_clock.move(61)
        # The due timers run while the file is still being fetched.
        await asyncio.sleep(0.001)
        fetch.set()
        await rig.settle()
        step = await rig.step(client, session_id, "req-1")
        assert (_reads(step), len(step["reply_files"])) == (COMPLETED, 1)


# -- telling the agent ---------------------------------------------------------------


def _over_the_limit(monkeypatch, case: str) -> tuple[HeldAgent, dict[str, Any]]:
    """An agent whose exchange Hybro ends, and the send's body: at the time limit,
    or at a file."""
    if case == "time limit":
        return HeldAgent(), MINUTE
    file = text_artifact_update()
    file["artifact"]["parts"] = [CSV] * 21
    return HeldAgent(opening=[{"artifactUpdate": file}]), {}


@pytest.mark.parametrize("case", ["time limit", "files"])
@pytest.mark.parametrize("end", ["stored", "failed", "canceled first"])
async def test_an_end_of_hybros_own_tells_the_agent_once(
    make_rig, monkeypatch, step_clock, case, end
):
    agent, body = _over_the_limit(monkeypatch, case)
    rig = await make_rig(stub=agent.stub, transport=agent.transport)
    # After the send's commit, and the task id's of the working frame.
    hold = CommitHold(rig.mongo, at="start", skip=2 if case == "time limit" else 1)
    code = "time_limit_exceeded" if case == "time limit" else "agent_file_unusable"
    told = ["CancelTask task-1"]

    def log() -> list[str]:
        return [line for line in agent.log if line.startswith("CancelTask")]

    async with rig.client() as client:
        session_id = await _send(rig, client, **body)
        if case == "time limit":
            await until(lambda: agent.held == 1)
            step_clock.move(60)
        await hold.wait()
        if end == "failed":
            rig.mongo.fail_commit = RuntimeError("store down")
        elif end == "canceled first":
            await _stop(client, session_id, "cancel")
        assert log() == []
        hold.release.set()
        await rig.settle()
        step = await rig.step(client, session_id, "req-1")
        if end != "failed":
            assert log() == told
            reason = CANCELED if end == "canceled first" else ("failed", code)
            assert _reads(step) == reason
            return
        # Nothing follows the call: the next start reads the task's own end.
        assert (_reads(step), log()) == (WORKING, [])
        await _stop(client, session_id, "cancel")
        await rig.settle()
        assert _reads(await rig.step(client, session_id, "req-1")) == CANCELED
    assert log() == []
