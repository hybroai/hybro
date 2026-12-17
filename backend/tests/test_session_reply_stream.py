"""The Session stream after a reply: one ``working`` frame, in log order.

Plan 4.8, R17 and R19; tests 17a and 19 (the ``question`` frame's round).
"""

from __future__ import annotations

import pytest

from common.dto import RunInfo, RunState
from tests.test_session_event_stream import (
    CONV,
    _events,
    _held_question,
    follow,
    read,
    run,
)
from tests.test_session_facade import STARTED, WAITING, make_harness, settled


def _run_info() -> RunInfo:
    return RunInfo(
        run_id="run-cr-1",
        conversation_id=CONV,
        state=RunState.AWAITING_INPUT,
        trigger_message_id="msg-1",
    )


async def _opted_in(*, list_round: int = 0):
    h = make_harness()
    await h.send(agent_questions="client")
    h.approvals.client_questions = [
        _held_question().model_copy(update={"round": list_round})
    ]
    h.engine.runs = [_run_info()]
    reads = []
    read_questions = h.approvals.get_client_questions

    async def counted(conversation_id, run_ids):
        reads.append(conversation_id)
        return await read_questions(conversation_id, run_ids)

    h.approvals.get_client_questions = counted
    await run(h, STARTED)
    return h, reads


async def _question(
    h, action: str, *, interaction_id: str = "inter-1", round: int = 0
) -> int:
    payload = {
        "client_request_id": "cr-1",
        "run_id": "run-cr-1",
        "interaction_id": interaction_id,
        "request_ids": ["q1"],
        "action": action,
    }
    if round:
        payload["round"] = round
    await h.events.append(
        conversation_id=CONV,
        kind="client_question",
        payload_public=payload,
        event_id=f"client-question:{interaction_id}:{action}:{round}",
    )
    return await h.events.latest_seq(CONV)


def _shape(frames) -> list[tuple[str, str | None]]:
    return [
        (frame.event, frame.data.get("state") if frame.event == "step_state" else None)
        for frame in _events(frames)
    ]


@pytest.mark.asyncio
async def test_the_reply_of_the_held_question_sends_one_working_frame():
    h, reads = await _opted_in()
    await _question(h, "held")
    seq = await _question(h, "replied")
    [replied] = [
        record
        for record in await h.events.read_range(CONV, after=0, limit=100)
        if record["room_seq"] == seq
    ]

    frames = await read((await follow(h)).frames(), events=4)

    assert _shape(frames) == [
        ("step_state", "working"),
        ("question", None),
        ("step_state", "waiting_on_client"),
        ("step_state", "working"),
    ]
    working = _events(frames)[3]
    assert working.id == seq
    assert working.data["client_request_id"] == "cr-1"
    # The record's time (the in-memory log stores none).
    assert working.data["at"] == replied.get("ts")
    # The question was read for the hold only, never for the reply.
    assert len(reads) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "later_hold", [("inter-1", 1), ("inter-2", 1)], ids=["re-ask", "new-question"]
)
async def test_a_later_hold_before_the_reply_record_keeps_waiting(later_hold):
    h, _reads = await _opted_in()
    await _question(h, "held")
    interaction_id, round_ = later_hold
    await _question(h, "held", interaction_id=interaction_id, round=round_)
    await _question(h, "replied")
    await run(h, settled("completed"))

    frames = await read((await follow(h)).frames(), events=10, limit=20)

    states = [state for event, state in _shape(frames) if event == "step_state"]
    assert states[:3] == ["working", "waiting_on_client", "waiting_on_client"]
    # Nothing for the late reply: the next frame is the Step's end.
    assert states[3] != "working"


@pytest.mark.asyncio
async def test_a_reply_record_after_the_step_ended_sends_nothing():
    h, _reads = await _opted_in()
    await _question(h, "held")
    await run(h, settled("completed"))
    await _question(h, "replied")

    frames = await read((await follow(h)).frames(), events=10, limit=20)

    states = [state for event, state in _shape(frames) if event == "step_state"]
    assert "working" not in states[1:]


@pytest.mark.asyncio
async def test_a_reply_record_after_the_owner_was_asked_sends_nothing():
    h, _reads = await _opted_in()
    await _question(h, "held")
    await run(h, WAITING)
    await _question(h, "replied")
    await run(h, settled("completed"))

    frames = await read((await follow(h)).frames(), events=10, limit=20)

    states = [state for event, state in _shape(frames) if event == "step_state"]
    assert states[:3] == ["working", "waiting_on_client", "waiting_on_owner"]
    assert states[3] != "working"


@pytest.mark.asyncio
async def test_a_reader_after_the_hold_sends_nothing_for_the_reply():
    h, _reads = await _opted_in()
    held = await _question(h, "held")
    await _question(h, "replied")
    await run(h, settled("completed"))

    frames = await read((await follow(h, after=held)).frames(), events=1)

    assert [state for event, state in _shape(frames)] != ["working"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("record_round", "list_round"), [(0, 1), (1, 0)], ids=["list-ahead", "list-behind"]
)
async def test_no_question_frame_when_the_rounds_disagree(record_round, list_round):
    h, _reads = await _opted_in(list_round=list_round)
    await _question(h, "held", round=record_round)

    frames = await read((await follow(h)).frames(), events=2)

    assert _shape(frames) == [
        ("step_state", "working"),
        ("step_state", "waiting_on_client"),
    ]


@pytest.mark.asyncio
async def test_the_question_frame_carries_its_round():
    h, _reads = await _opted_in(list_round=1)
    await _question(h, "held", round=1)

    frames = await read((await follow(h)).frames(), events=3)

    question = _events(frames)[1]
    assert question.event == "question"
    assert question.data["round"] == 1
