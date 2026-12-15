"""The log orderings a Step's question statuses are read from.

A Step read projects each question's status from the room event log, and
from the Run's own record of a pass on that the log has not caught up with.
These tests pin the orderings that projection relies on, against the
in-process kernel and the real HITL service:

- a pass on answers ``passed_on`` only after its ``run_waiting_input``;
- a pass on recorded in the Run but not yet in the log reads ``held`` there,
  and the pass on answers ``pending`` (503 ``pass_on_pending``);
- an answer sent while the pass on publishes is refused as
  ``pass_on_pending``, never accepted and lost;
- the owner's Reject of a rule's ask is in the log before ``run_resumed``.

Each also reads the Step's ``question_states`` at the point it pins, through
the Session's own projection and the router's read of the Run.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from common.dto.hitl import ClientAnswerItem
from session.client_questions import ClientQuestions
from session.waiter import CorrelatedOutcome
from tests._reply_harness import Flow
from tests.test_rule_ask_reconciler import (
    _answer,
    _owner_and_a_held_step,
    _owner_and_two_held_calls,
    _question_for,
    _the_question,
)
from tests.test_session_client_questions import Grants


def _shape(record: dict[str, Any]) -> tuple[str, ...]:
    """A record as (kind, its action or run event type)."""
    payload = record["payload_public"]
    if record["kind"] == "client_question":
        return ("client_question", payload["action"])
    if record["kind"] == "run_event":
        return ("run_event", payload["type"])
    return (record["kind"],)


def _question_shapes(records: list[dict[str, Any]]) -> list[tuple[str, ...]]:
    return [
        _shape(record)
        for record in records
        if record["kind"] in {"client_question", "hitl_request", "hitl_response"}
        or (
            record["kind"] == "run_event"
            and record["payload_public"]["type"]
            in {"run_waiting_input", "run_resumed", "run_settled"}
        )
    ]


async def _states(
    records: list[dict[str, Any]],
    client_request_id: str,
    router: Any = None,
) -> list[tuple[Any, ...]]:
    """The Step's question states over these records, as a Step read lists
    them for a granted client: (question, status, round, decision, seq set)."""
    outcome = CorrelatedOutcome()
    for record in records:
        outcome.absorb(record, client_request_id)
    questions = ClientQuestions(
        approvals=SimpleNamespace(
            get_pass_on_stages=(
                router.get_pass_on_stages if router is not None else _no_run_read
            )
        ),
        grants=Grants(True),
    )
    read = await questions.states(
        SimpleNamespace(
            session_id="sess-1", conversation_id="room-1", agent_questions="client"
        ),
        outcome,
        client=SimpleNamespace(client_id="client-1"),
    )
    assert not read.partial
    return [
        (
            item.question_id,
            item.status,
            item.round,
            item.decision,
            item.seq is not None,
        )
        for item in read.states
    ]


async def _no_run_read(*_args):
    raise AssertionError("no held question: the Run is not read")


async def _flow_states(flow: Flow, records=None) -> list[tuple[Any, ...]]:
    return await _states(
        flow.records if records is None else records,
        flow.client_request_id,
        flow.router,
    )


async def _pass_on_recorded(flow: Flow) -> bool:
    entry = await flow.entry()
    return "pass_on:interaction-1:1" in entry.processed_observation_ids


@pytest.mark.asyncio
async def test_a_pass_on_answers_passed_on_after_its_run_waiting_input():
    flow = await Flow.start()
    assert _question_shapes(flow.records) == [("client_question", "held")]
    assert await _flow_states(flow) == [("interaction-1", "held", 0, None, True)]

    assert await flow.pass_on() == "passed_on"

    assert await _flow_states(flow) == [("interaction-1", "passed_on", 0, None, True)]

    assert _question_shapes(flow.records) == [
        ("client_question", "held"),
        ("client_question", "passed_on"),
        ("hitl_request",),
        ("run_event", "run_waiting_input"),
    ]
    [waiting] = [
        record
        for record in flow.records
        if _shape(record) == ("run_event", "run_waiting_input")
    ]
    assert waiting["payload_public"]["payload"]["interaction_id"] == "interaction-1"


@pytest.mark.asyncio
async def test_the_passed_on_record_precedes_the_publication(monkeypatch):
    """A read cut while the pass on publishes sees ``passed_on`` and then
    every item's ``hitl_request``, and ``run_waiting_input`` last."""
    flow = await Flow.start()
    cuts: dict[str, list[dict[str, Any]]] = {}
    states: dict[str, list[tuple[Any, ...]]] = {}
    emit = flow.emit_checked

    async def cut(event):
        kind = getattr(event, "run_event_type", None) or type(event).__name__
        if kind not in cuts:
            cuts[kind] = list(flow.records)
            # A Step read at this point: the log so far and the Run as it is.
            states[kind] = await _flow_states(flow, cuts[kind])
        return await emit(event)

    monkeypatch.setattr(flow, "emit_checked", cut)
    flow.a2a.hitl_delivery.emit_checked = cut

    assert await flow.pass_on() == "passed_on"

    # Before the first hitl_request: the pass on is recorded, nothing shown.
    assert _question_shapes(cuts["HITLRequestEvent"]) == [
        ("client_question", "held"),
        ("client_question", "passed_on"),
    ]
    # Before run_waiting_input: every item is in the log.
    assert _question_shapes(cuts["run_waiting_input"]) == [
        ("client_question", "held"),
        ("client_question", "passed_on"),
        ("hitl_request",),
    ]
    # Never absent while it publishes: passing_on until run_waiting_input.
    passing_on = [("interaction-1", "passing_on", 0, None, True)]
    assert states["HITLRequestEvent"] == passing_on
    assert states["run_waiting_input"] == passing_on


@pytest.mark.asyncio
async def test_a_pass_on_recorded_before_its_passed_on_record_is_pending(
    monkeypatch,
):
    """The gap: the Run holds the pass on; the log still reads ``held``."""
    flow = await Flow.start()
    record = flow.a2a.record_client_question

    async def fail_passed_on(**kwargs):
        if kwargs["action"] == "passed_on":
            raise RuntimeError("the log write failed")
        return await record(**kwargs)

    monkeypatch.setattr(flow.a2a, "record_client_question", fail_passed_on)

    assert await flow.pass_on() == "pending"

    assert await _pass_on_recorded(flow)
    assert _question_shapes(flow.records) == [("client_question", "held")]
    # The read takes it from the Run: passing_on, with no log record.
    assert await _flow_states(flow) == [("interaction-1", "passing_on", 0, None, False)]
    # A repeat answers from the Run's record; it delivers nothing again.
    assert await flow.pass_on() == "pending"
    assert _question_shapes(flow.records) == [("client_question", "held")]

    monkeypatch.undo()
    publishing: list[list[tuple[Any, ...]]] = []
    emit = flow.a2a.hitl_delivery.emit_checked

    async def cut(event):
        if type(event).__name__ == "HITLRequestEvent" and not publishing:
            publishing.append(await _flow_states(flow))
        return await emit(event)

    flow.a2a.hitl_delivery.emit_checked = cut
    await flow.drive()

    # After the kernel runs: passing_on from its record, then passed_on.
    assert publishing == [[("interaction-1", "passing_on", 0, None, True)]]
    assert await _flow_states(flow) == [("interaction-1", "passed_on", 0, None, True)]

    assert _question_shapes(flow.records) == [
        ("client_question", "held"),
        ("client_question", "passed_on"),
        ("hitl_request",),
        ("run_event", "run_waiting_input"),
    ]
    assert await flow.pass_on() == "passed_on"


@pytest.mark.asyncio
async def test_an_answer_while_the_pass_on_publishes_is_pass_on_pending(
    monkeypatch,
):
    """An answer between ``run_waiting_input`` and the surface checkpoint is
    refused as retryable, never accepted and then lost."""
    flow = await Flow.start()
    answered: list[str] = []
    control = flow.control

    async def answer_in_the_window(kind, run_id, interaction_id, request_ids):
        await control(kind, run_id, interaction_id, request_ids)
        if kind == "run_waiting_input" and not answered:
            answered.append(
                await flow.router.answer_client_question(
                    "room-1",
                    interaction_id,
                    items=[ClientAnswerItem(item_id="q1", value="Rome")],
                    answer=None,
                    responder_id="user-1",
                    answered_by_client_id="client-1",
                )
            )

    monkeypatch.setattr(flow, "control", answer_in_the_window)
    flow.a2a.canonical_hitl_control = answer_in_the_window

    assert await flow.pass_on() == "passed_on"

    assert answered == ["pass_on_pending"]
    assert flow.of_kind("hitl_response") == []
    assert await flow.hitl.read_answer_record("interaction-1", 1) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["Reject", "Approve"])
async def test_a_rule_s_ask_answer_is_logged_before_run_resumed(decision):
    world = await _owner_and_two_held_calls()
    first = await _question_for(world, "call-1")
    cuts: list[list[dict[str, Any]]] = []
    emit = world.room.publisher.emit_checked_identified

    async def cut_at_resume(event):
        if getattr(event, "run_event_type", None) == "run_resumed" and not cuts:
            cuts.append(
                await world.room.store.read_range(
                    "room-1", after=-1, limit=10_000, include_skipped=False
                )
            )
        return await emit(event)

    client_request_id = world.store.runs[world.run_id].client_request_id

    world.room.publisher.emit_checked_identified = cut_at_resume

    applied = await _answer(world, first, decision)

    assert applied["status"] == "applied"
    [before_resume] = cuts
    responses = [
        record["payload_public"]
        for record in before_resume
        if record["kind"] == "hitl_response"
        and record["payload_public"]["interaction_id"] == first.interaction_id
    ]
    assert [
        (item["status"], item["answer_text"], item["answered_by"]) for item in responses
    ] == [("responded", decision, "owner")]
    assert not any(
        record["kind"] == "run_event"
        and record["payload_public"]["type"] == "run_resumed"
        for record in before_resume
    )
    # Before the Run resumes, the decision already reads (O-4).
    states = await _states(before_resume, client_request_id)
    assert states[0] == (first.interaction_id, "answered", 0, decision.lower(), True)
    records = await world.room.store.read_range(
        "room-1", after=-1, limit=10_000, include_skipped=False
    )
    shapes = [
        _shape(record)
        for record in records
        if record["payload_public"].get("interaction_id") == first.interaction_id
        or (record["payload_public"].get("payload") or {}).get("interaction_id")
        == first.interaction_id
    ]
    assert shapes == [
        ("hitl_request",),
        ("run_event", "run_waiting_input"),
        ("hitl_response",),
        ("run_event", "run_resumed"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["Reject", "Approve"])
async def test_a_steps_rule_answer_is_logged_before_run_resumed(decision):
    world = await _owner_and_a_held_step()
    question = await _the_question(world)
    cuts: list[list[dict[str, Any]]] = []
    emit = world.room.publisher.emit_checked_identified

    async def log() -> list[dict[str, Any]]:
        return await world.room.store.read_range(
            "room-1", after=-1, limit=10_000, include_skipped=False
        )

    async def cut_at_resume(event):
        if getattr(event, "run_event_type", None) == "run_resumed" and not cuts:
            cuts.append(await log())
        return await emit(event)

    world.room.publisher.emit_checked_identified = cut_at_resume
    client_request_id = world.store.runs[world.run_id].client_request_id

    applied = await _answer(world, question, decision)

    assert applied["status"] == "applied"
    [before_resume] = cuts
    waiting = [("hitl_request",), ("run_event", "run_waiting_input")]
    assert _question_shapes(before_resume) == [*waiting, ("hitl_response",)]
    [response] = [
        record["payload_public"]
        for record in before_resume
        if record["kind"] == "hitl_response"
    ]
    assert (
        response["interaction_id"],
        response["status"],
        response["answer_text"],
        response["answered_by"],
    ) == (question.interaction_id, "responded", decision, "owner")
    # Before the Run resumes, the decision already reads.
    states = await _states(before_resume, client_request_id)
    assert states == [(question.interaction_id, "answered", 0, decision.lower(), True)]
    assert _question_shapes(await log()) == [
        *waiting,
        ("hitl_response",),
        ("run_event", "run_resumed"),
    ]


@pytest.mark.asyncio
async def test_a_recorded_pass_on_of_a_canceled_run_reads_canceled(monkeypatch):
    """A pass on that never reached the log, then the Step is canceled: the
    read gives ``canceled`` before the end and after it."""
    flow = await Flow.start()
    record = flow.a2a.record_client_question

    async def fail_passed_on(**kwargs):
        if kwargs["action"] == "passed_on":
            raise RuntimeError("the log write failed")
        return await record(**kwargs)

    monkeypatch.setattr(flow.a2a, "record_client_question", fail_passed_on)
    assert await flow.pass_on() == "pending"
    monkeypatch.undo()

    await flow.cancel()

    assert (await flow.run()).status in {"canceling", "canceled"}
    canceled = [("interaction-1", "canceled", 0, None, False)]
    assert await _flow_states(flow) == canceled
    if (await flow.run()).status == "canceling":
        await flow.drive()
    assert (await flow.run()).status == "canceled"
    await flow.settle_projection()
    assert _question_shapes(flow.records)[-1] == ("run_event", "run_settled")
    assert ("client_question", "passed_on") not in _question_shapes(flow.records)
    assert await _flow_states(flow) == canceled
