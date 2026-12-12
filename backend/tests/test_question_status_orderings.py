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
"""

from __future__ import annotations

from typing import Any

import pytest

from common.dto.hitl import ClientAnswerItem
from tests._reply_harness import Flow
from tests.test_rule_ask_reconciler import (
    _answer,
    _owner_and_two_held_calls,
    _question_for,
)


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


async def _pass_on_recorded(flow: Flow) -> bool:
    entry = await flow.entry()
    return "pass_on:interaction-1:1" in entry.processed_observation_ids


@pytest.mark.asyncio
async def test_a_pass_on_answers_passed_on_after_its_run_waiting_input():
    flow = await Flow.start()
    assert _question_shapes(flow.records) == [("client_question", "held")]

    assert await flow.pass_on() == "passed_on"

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
    emit = flow.emit_checked

    async def cut(event):
        kind = getattr(event, "run_event_type", None) or type(event).__name__
        cuts.setdefault(kind, list(flow.records))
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
    # A repeat answers from the Run's record; it delivers nothing again.
    assert await flow.pass_on() == "pending"
    assert _question_shapes(flow.records) == [("client_question", "held")]

    monkeypatch.undo()
    await flow.drive()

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
