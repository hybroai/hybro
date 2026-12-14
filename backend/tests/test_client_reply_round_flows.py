"""Rounds across several questions on one call, as whole flows (plan 4.6).

Tests 8c (X, Y, X; and R15/R20 with an approved permission question; the
variant that passes X on first is not reachable apart from R20: Y follows X
only once X is answered, and its re-ask then waits), 8e
(a question after an answer) and 8f (R15's other side: an answer recovered
on a replied call is sent once).
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from common.dto.hitl import ClientAnswerItem, HITLQuestionAnswer
from execution.orchestrator.a2a_runtime.errors import AmbiguousRemoteEffectError
from execution.orchestrator.a2a_runtime.models import DurableHITLAnswerRecord
from execution.orchestrator_routing import step_result_from_stored
from session.waiter import CorrelatedOutcome
from tests._reply_harness import (
    Flow,
    accepted_receipt,
    completed_receipt,
    question_receipt,
    question_spec,
)
from tests.orchestrator_harness.in_memory import _stored_step_result
from tests.test_question_status_orderings import _states

X = "interaction-1"
Y = "interaction-2"
Z = "interaction-3"
QUESTION_REPEATED_MESSAGE = (
    "The agent asked again a question it had already asked in this step, so "
    "the step cannot go on. Start a new step."
)


def _asks(spec, observation_id: str):
    return lambda command: question_receipt(
        spec, observation_id=observation_id, cursor=command.command_id
    )


def _completes():
    return lambda command: completed_receipt(cursor=command.command_id)


def _holds(flow: Flow) -> list[tuple[str, int]]:
    return [
        (
            record["payload_public"]["interaction_id"],
            record["payload_public"]["round"],
        )
        for record in flow.of_kind("client_question")
        if record["payload_public"]["action"] == "held"
    ]


async def _listed(flow: Flow):
    return await flow.router.get_client_questions("room-1", [flow.run_id])


async def _settle(flow: Flow) -> None:
    """The observations phase, then a drive: the kernel takes what is due."""
    await flow.observations_phase()
    await flow.drive()


async def _held(flow: Flow, interaction_id: str, round_: int) -> None:
    await _settle(flow)
    run = await flow.run()
    assert run.status == "waiting_external"
    entry = await flow.entry()
    assert entry.held_interaction_id == interaction_id
    assert entry.client_question_round == round_
    [listed] = await _listed(flow)
    assert (listed.interaction_id, listed.round) == (interaction_id, round_)


async def _client_answer(flow: Flow, interaction_id: str) -> str:
    return await flow.router.answer_client_question(
        "room-1",
        interaction_id,
        items=[ClientAnswerItem(item_id="q1", value="Rome")],
        answer=None,
        responder_id="user-1",
        answered_by_client_id="client-1",
    )


async def _y_parked_by_call_recovery(flow: Flow) -> None:
    """The reply to X is acknowledged; a poll fails; the inspection finds Y.

    Call recovery's park abandons nothing, so X stays unabandoned.
    """
    flow.agent.continuations.append(accepted_receipt())
    assert await flow.reply("r-x") == "replied"
    command_id = (await flow.call()).client_replies[0].command_id
    flow.agent.inspections.append(AmbiguousRemoteEffectError("poll failed"))
    await flow.recover_one_call()
    flow.agent.inspections.append(
        question_receipt(
            question_spec(Y, prompt="Which date?"),
            observation_id="ask-y",
            cursor=command_id,
        )
    )
    await flow.recover_one_call()
    assert (await flow.call()).pending_interaction_id == Y


# -- 8c: X, Y, X -------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("last", ["reply", "pass_on", "answer"])
async def test_x_y_x_holds_x_at_round_two_and_takes_each_action(last):
    flow = await Flow.start()
    await _y_parked_by_call_recovery(flow)
    await _held(flow, Y, 1)
    flow.agent.continuations.append(_asks(question_spec(X), "re-ask-x"))
    assert await flow.reply("r-y", interaction_id=Y) == "replied"

    await _held(flow, X, 2)

    # A hold record of its own for round 2 (the round-qualified keys are
    # pinned in test_client_reply_records).
    assert _holds(flow) == [(X, 0), (Y, 1), (X, 2)]
    assert flow.of_kind("hitl_request") == []
    if last == "reply":
        flow.agent.continuations.append(_completes())
        assert await flow.reply("r-x2") == "replied"
    elif last == "pass_on":
        assert await flow.pass_on() == "passed_on"
    else:
        flow.agent.continuations.append(_completes())
        assert await _client_answer(flow, X) == "answered"


async def _x_shown_then_y_by_call_recovery(flow: Flow, *, answer: str) -> None:
    """X reaches the owner and is answered; call recovery's inspection parks Y.

    ``answer`` is who answers X: ``owner`` after a pass on (or straight to the
    owner when X is not held), or ``client`` after a pass on, as B5 does.
    """
    if (await flow.entry()).held_interaction_id is not None:
        assert await flow.pass_on() == "passed_on"
    await flow.drive()
    flow.agent.continuations.append(accepted_receipt())
    if answer == "owner":
        await flow.router.route_hitl_answer(
            interaction_id=X,
            answers=[{"request_id": "q1", "user_input": "approve"}],
            responder_id="user-1",
            conversation_id="room-1",
        )
    else:
        assert await _client_answer(flow, X) == "answered"
    assert (await flow.call()).state == "working"
    # A poll fails; call recovery's inspection parks Y.
    flow.agent.inspections.append(AmbiguousRemoteEffectError("poll failed"))
    await flow.recover_one_call()
    flow.agent.inspections.append(
        question_receipt(question_spec(Y, prompt="Which date?"), observation_id="ask-y")
    )
    await flow.recover_one_call()
    await _held(flow, Y, 0)


async def _re_ask_of_x_fails_the_step(flow: Flow, spec) -> None:
    """The client replies to Y; the agent asks X again; the Step fails."""
    flow.agent.continuations.append(_asks(spec, "re-ask-x"))
    assert await flow.reply("r-y", interaction_id=Y) == "replied"
    sent = len(flow.agent.messages)
    held_before = len(_holds(flow))
    requests_before = len(flow.of_kind("hitl_request"))

    await _settle(flow)

    run = await flow.run()
    assert run.status == "failed"
    assert run.terminal_reason == "agent_question_repeated"
    # R15: the old answer is not sent again, and nothing else is.
    assert len(flow.agent.messages) == sent
    # The re-ask is neither held for the client nor published.
    assert len(_holds(flow)) == held_before
    assert len(flow.of_kind("hitl_request")) == requests_before
    assert [row.interaction_id for row in await _listed(flow)] == []
    await flow.cycle()
    assert len(flow.agent.messages) == sent
    # The Run's termination ended the call.
    assert (await flow.call()).state == "canceled"
    assert (await flow.run()).status == "failed"


@pytest.mark.asyncio
async def test_a_re_ask_of_an_approved_permission_question_fails_the_step():
    """R15 and R20: the example of 4.6, and #332's path A."""
    flow = await Flow.start(
        kinds=("questionnaire", "policy_decision"),
        spec=question_spec(X, kind="policy_decision"),
    )
    await _x_shown_then_y_by_call_recovery(flow, answer="owner")
    await _re_ask_of_x_fails_the_step(flow, question_spec(X, kind="policy_decision"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "answer"),
    [
        # X is not held for the client: it surfaces straight to the owner.
        ("policy_decision", "owner"),
        # The client answers X itself after a pass on, as B5 does.
        ("questionnaire", "client"),
    ],
    ids=["straight-to-owner", "client-answer"],
)
async def test_a_re_ask_of_a_shown_question_fails_the_step(kind, answer):
    spec = question_spec(X, kind=kind)
    flow = await Flow.start(spec=spec)
    await _x_shown_then_y_by_call_recovery(flow, answer=answer)
    await _re_ask_of_x_fails_the_step(flow, spec)


@pytest.mark.asyncio
async def test_the_client_s_view_of_a_step_ended_by_a_re_ask():
    """Test 3: the re-ask writes no question record, and a late owner frame
    for X cannot move it; the Step reads ``agent_question_repeated``."""
    spec = question_spec(X, kind="policy_decision")
    flow = await Flow.start(kinds=("questionnaire", "policy_decision"), spec=spec)
    await _x_shown_then_y_by_call_recovery(flow, answer="owner")
    await _re_ask_of_x_fails_the_step(flow, spec)
    await flow.settle_projection()

    expected = [(X, "answered", 0, None, True), (Y, "replied", 0, None, True)]
    states = await _states(flow.records, flow.client_request_id, flow.router)
    assert sorted(states) == expected
    answered_by = await _answered_by(flow, X)
    assert answered_by == "owner"

    # A late error frame for X has the same rank as ``answered``: ignored.
    (response,) = [
        record
        for record in flow.of_kind("hitl_response")
        if record["payload_public"].get("interaction_id") == X
    ]
    late = {
        **response,
        "room_seq": len(flow.records) + 1,
        "payload_public": {**response["payload_public"], "status": "error"},
    }
    flow.records.append(late)
    states = await _states(flow.records, flow.client_request_id, flow.router)
    assert sorted(states) == expected

    result = step_result_from_stored(_stored_step_result(await flow.run()))
    assert result.error is not None
    assert result.error.code == "agent_question_repeated"
    assert result.error.message == QUESTION_REPEATED_MESSAGE
    assert (result.error.agent_code, result.error.agent_message) == (None, None)


async def _answered_by(flow: Flow, interaction_id: str) -> str | None:
    outcome = CorrelatedOutcome()
    for record in flow.records:
        outcome.absorb(record, flow.client_request_id)
    return outcome.question_tracks[interaction_id].answered_by


# -- 8e: a question after an answer -----------------------------------------------


async def _y_held_at_round_one(flow: Flow) -> None:
    flow.agent.continuations.append(
        _asks(question_spec(Y, prompt="Which date?"), "ask-y")
    )
    assert await flow.reply("r-x") == "replied"
    await _held(flow, Y, 1)


@pytest.mark.asyncio
async def test_z_after_the_client_s_answer_is_held_at_round_one():
    flow = await Flow.start()
    await _y_held_at_round_one(flow)
    flow.agent.continuations.append(
        _asks(question_spec(Z, prompt="Which hotel?"), "ask-z")
    )

    assert await _client_answer(flow, Y) == "answered"

    await _held(flow, Z, 1)
    flow.agent.continuations.append(_completes())
    assert await flow.reply("r-z", interaction_id=Z) == "replied"


@pytest.mark.asyncio
async def test_z_after_the_owner_s_answer_is_held_at_round_one():
    flow = await Flow.start()
    await _y_held_at_round_one(flow)
    assert await flow.pass_on(Y) == "passed_on"
    await flow.drive()
    flow.agent.continuations.append(
        _asks(question_spec(Z, prompt="Which hotel?"), "ask-z")
    )

    await flow.router.route_hitl_answer(
        interaction_id=Y,
        answers=[{"request_id": "q1", "user_input": "Rome"}],
        responder_id="user-1",
        conversation_id="room-1",
    )

    await _held(flow, Z, 1)
    flow.agent.continuations.append(_completes())
    assert await flow.reply("r-z", interaction_id=Z) == "replied"


@pytest.mark.asyncio
async def test_z_found_by_an_inspection_after_an_acknowledged_answer():
    flow = await Flow.start()
    await _y_held_at_round_one(flow)
    flow.agent.continuations.append(accepted_receipt())
    assert await _client_answer(flow, Y) == "answered"
    assert (await flow.call()).state == "working"
    flow.agent.inspections.append(
        question_receipt(
            question_spec(Z, prompt="Which hotel?"), observation_id="ask-z"
        )
    )
    await flow.recover_one_call()

    await _held(flow, Z, 1)
    flow.agent.continuations.append(_completes())
    assert await flow.reply("r-z", interaction_id=Z) == "replied"


# -- 8f: an answer recovered on a replied call -------------------------------------


@pytest.mark.asyncio
async def test_an_answer_stopped_before_its_marker_is_sent_once_on_a_replied_call():
    flow = await Flow.start()
    await _y_held_at_round_one(flow)
    assert await flow.pass_on(Y) == "passed_on"
    await flow.drive()
    call = await flow.call()
    sent = len(flow.agent.messages)
    # The owner's answer is recorded after the park; the process stops
    # before the answer's marker reaches the call.
    route = flow.hitl._interactions[Y][1]
    flow.hitl._answer_records[(Y, call.interaction_revision)] = DurableHITLAnswerRecord(
        interaction_id=Y,
        interaction_revision=call.interaction_revision,
        route_fingerprint=route.fingerprint,
        authenticated_answerer_id="user-1",
        answer_digest="digest-of-rome",
        answers=[
            HITLQuestionAnswer.model_validate(
                {"question_id": "q1", "answer": {"kind": "text", "text": "Rome"}}
            )
        ],
        verified_auth_reference_digests=[],
        verified_auth_references=[],
        applied_at=datetime.now(UTC),
    )
    assert call.continuation_command is None
    flow.agent.continuations.append(completed_receipt())

    await flow.cycle()
    await flow.cycle()

    answers = flow.agent.messages[sent:]
    assert len(answers) == 1
    assert answers[0].reply_id is None
    assert (await flow.call()).state == "completed"


# -- #332 path B: a re-ask of a question the call superseded ---------------------


async def _call_fails_for_the_repeated_question(flow: Flow, *, sent: int) -> None:
    """The end state of test 9: the call and the Run failed, nothing sent."""
    requests = len(flow.of_kind("hitl_request"))
    call = await flow.call()
    assert call.state == "failed"
    assert call.error_code == "agent_question_repeated"
    await _settle(flow)
    run = await flow.run()
    assert run.status == "failed"
    entry = await flow.entry()
    assert entry.state == "terminal"
    assert entry.buffered_terminal_result.error_code == "agent_question_repeated"
    await flow.cycle()
    assert len(flow.agent.messages) == sent
    assert len(flow.of_kind("hitl_request")) == requests
    assert [row.interaction_id for row in await _listed(flow)] == []


@pytest.mark.asyncio
async def test_a_re_ask_of_a_replied_question_superseded_by_its_reply_fails():
    """Reply only: X held and replied; Y in the reply's response; Y replied; X."""
    flow = await Flow.start()
    await _y_held_at_round_one(flow)
    flow.agent.continuations.append(_asks(question_spec(X), "re-ask-x"))

    assert await flow.reply("r-y", interaction_id=Y) == "replied"

    await _call_fails_for_the_repeated_question(flow, sent=len(flow.agent.messages))
    # The re-ask's response acknowledged the reply to Y.
    call = await flow.call()
    assert [reply.acknowledged_at is not None for reply in call.client_replies] == [
        True,
        True,
    ]


@pytest.mark.asyncio
async def test_a_re_ask_of_an_answered_question_superseded_by_its_answer_fails():
    """Owner then reply: X passed on and answered; Y in the answer's response."""
    flow = await Flow.start()
    assert await flow.pass_on() == "passed_on"
    await flow.drive()
    flow.agent.continuations.append(
        question_receipt(question_spec(Y, prompt="Which date?"), observation_id="ask-y")
    )
    await flow.router.route_hitl_answer(
        interaction_id=X,
        answers=[{"request_id": "q1", "user_input": "Rome"}],
        responder_id="user-1",
        conversation_id="room-1",
    )
    await _held(flow, Y, 0)
    flow.agent.continuations.append(_asks(question_spec(X), "re-ask-x"))

    assert await flow.reply("r-y", interaction_id=Y) == "replied"

    await _call_fails_for_the_repeated_question(flow, sent=len(flow.agent.messages))
