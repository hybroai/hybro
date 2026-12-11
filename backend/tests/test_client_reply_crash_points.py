"""A reply's crash points, each with the Agent's three answers (test 12).

Section 5 rows 5, 6, 7 and 7a, crossed with a result, a new question and the
same question asked again: at most one message reaches the Agent, the
binding is written once, the owner's view reads the reply, and a retry with
the same reply id writes a missing record and sends nothing again.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from tests._reply_harness import (
    REPLY_TEXT,
    Flow,
    completed_receipt,
    question_receipt,
    question_spec,
)

X = "interaction-1"
Y = "interaction-2"
ANSWERS = ["result", "new-question", "re-ask"]


def _answer(kind: str, cursor: str):
    if kind == "result":
        return completed_receipt(observation_id="answer", cursor=cursor)
    spec = (
        question_spec(Y, prompt="Which date?")
        if kind == "new-question"
        else (question_spec())
    )
    return question_receipt(spec, observation_id="answer", cursor=cursor)


def _observation(kind: str, cursor: str):
    receipt = _answer(kind, cursor)
    return receipt.terminal_observation or receipt.interaction_observation


async def _settle(flow: Flow) -> None:
    await flow.observations_phase()
    await flow.drive()


async def _the_answer_reached_the_step(flow: Flow, kind: str) -> None:
    run = await flow.run()
    if kind == "result":
        assert run.status == "completed"
        return
    asked = Y if kind == "new-question" else X
    entry = await flow.entry()
    assert entry.held_interaction_id == asked
    assert entry.client_question_round == 1
    assert run.status == "waiting_external"
    assert flow.of_kind("hitl_request") == []


async def _once(flow: Flow) -> None:
    assert len(flow.agent.messages) <= 1
    call = await flow.call()
    assert [binding.reply_id for binding in call.client_replies] == ["r-1"]
    rows = await flow.router.get_run_questions("room-1", [flow.run_id])
    [row] = [row for row in rows if row.interaction_id == X]
    assert row.reply_summaries == [REPLY_TEXT]


def _replied_records(flow: Flow) -> list[int]:
    return [
        record["payload_public"]["round"]
        for record in flow.of_kind("client_question")
        if record["payload_public"]["interaction_id"] == X
        and record["payload_public"]["action"] == "replied"
    ]


async def _retry_sends_nothing(flow: Flow) -> None:
    sent = len(flow.agent.messages)
    assert await flow.reply() == "replied"
    assert len(flow.agent.messages) == sent
    assert _replied_records(flow) == [0]
    await _once(flow)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ANSWERS)
async def test_row_5_a_crash_before_the_record(monkeypatch, kind):
    flow = await Flow.start()
    flow.kicks.close()
    record = flow.a2a.record_client_question

    async def crashed(**kwargs):
        if kwargs.get("action") == "replied":
            raise RuntimeError("process died")
        return await record(**kwargs)

    monkeypatch.setattr(flow.a2a, "record_client_question", crashed)
    assert await flow.reply() == "unavailable"
    monkeypatch.setattr(flow.a2a, "record_client_question", record)
    assert _replied_records(flow) == []
    flow.agent.continuations.append(lambda command: _answer(kind, command.command_id))

    await flow.continuation_phase()
    await _settle(flow)

    assert len(flow.agent.messages) == 1
    await _the_answer_reached_the_step(flow, kind)
    await _once(flow)
    await _retry_sends_nothing(flow)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ANSWERS)
async def test_row_6_a_crash_before_the_kick_ran(kind):
    flow = await Flow.start()
    flow.kicks.close()
    assert await flow.reply() == "replied"
    assert flow.agent.messages == []
    flow.agent.continuations.append(lambda command: _answer(kind, command.command_id))

    await flow.continuation_phase()
    await _settle(flow)

    assert len(flow.agent.messages) == 1
    await _the_answer_reached_the_step(flow, kind)
    await _once(flow)
    await _retry_sends_nothing(flow)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ANSWERS)
async def test_row_7_a_kick_killed_mid_send(kind):
    flow = await Flow.start()

    async def killed(_command):
        raise asyncio.CancelledError

    flow.agent.before_continue = killed
    assert await flow.reply() == "replied"
    flow.agent.before_continue = None
    call = await flow.call()
    assert call.continuation_state == "dispatching"
    command_id = call.continuation_command.command_id
    # The killed kick's claim has expired; the continuation phase inspects.
    await flow.set_call(
        claim_owner=None,
        claim_expires_at=None,
        next_attempt_at=datetime.now(UTC) - timedelta(seconds=1),
    )
    flow.agent.inspections.append(_answer(kind, command_id))

    await flow.continuation_phase()
    await _settle(flow)

    assert len(flow.agent.messages) == 1
    if kind == "re-ask":
        # R3: the same question, with no proof the reply arrived, is a stale
        # snapshot; the call stays uncertain and recovery asks again later.
        call = await flow.call()
        assert call.continuation_command is not None
        assert call.state == "delivery_uncertain"
        assert (await flow.run()).status == "waiting_external"
        assert flow.of_kind("hitl_request") == []
    else:
        await _the_answer_reached_the_step(flow, kind)
    await _once(flow)
    await _retry_sends_nothing(flow)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ANSWERS)
async def test_row_7a_a_crash_after_the_answer_s_inbox_record(kind):
    flow = await Flow.start()
    flow.kicks.close()
    assert await flow.reply() == "replied"
    command_id = (await flow.call()).client_replies[0].command_id
    await flow.set_call(continuation_state="dispatching")
    # The Agent's answer was recorded, then the process died before the
    # ledger apply; the observations phase replays the row.
    await flow.ingress.record(_observation(kind, command_id))

    await _settle(flow)

    assert flow.agent.messages == []
    await _the_answer_reached_the_step(flow, kind)
    await _once(flow)
    await _retry_sends_nothing(flow)
